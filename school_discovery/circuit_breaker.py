from __future__ import annotations

import asyncio
import math
import time
from collections import deque
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from enum import StrEnum
from typing import Generic, TypeVar


T = TypeVar("T")


class CircuitState(StrEnum):
    CLOSED = "CLOSED"
    OPEN = "OPEN"
    HALF_OPEN = "HALF_OPEN"


class CircuitBreakerOpenError(RuntimeError):
    def __init__(self, dependency: str, retry_after_seconds: float) -> None:
        super().__init__(f"Circuit breaker is OPEN for {dependency}")
        self.dependency = dependency
        self.retry_after_seconds = max(0.0, retry_after_seconds)


@dataclass(frozen=True)
class CircuitBreakerSnapshot:
    dependency: str
    state: CircuitState
    calls: int
    successes: int
    failures: int
    rejected_calls: int
    failure_rate_percent: float
    window_calls: int
    open_remaining_seconds: float
    recovery_transitions: int
    enabled: bool


class AsyncCircuitBreaker(Generic[T]):
    """Concurrency-safe circuit breaker around one logical dependency call."""

    def __init__(
        self,
        dependency: str,
        *,
        failure_rate_threshold: float = 50.0,
        sliding_window_size: int = 10,
        minimum_calls: int = 5,
        open_duration_seconds: float = 10.0,
        half_open_max_calls: int = 2,
        enabled: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
        failure_predicate: Callable[[Exception], bool] | None = None,
        success_predicate: Callable[[T], bool] | None = None,
    ) -> None:
        if not dependency:
            raise ValueError("dependency must not be empty")
        if not math.isfinite(failure_rate_threshold) or not (
            0 < failure_rate_threshold <= 100
        ):
            raise ValueError("failure_rate_threshold must be in (0, 100]")
        if sliding_window_size < 1:
            raise ValueError("sliding_window_size must be positive")
        if not 1 <= minimum_calls <= sliding_window_size:
            raise ValueError(
                "minimum_calls must be between 1 and sliding_window_size"
            )
        if not math.isfinite(open_duration_seconds) or open_duration_seconds <= 0:
            raise ValueError("open_duration_seconds must be finite and positive")
        if half_open_max_calls < 1:
            raise ValueError("half_open_max_calls must be positive")

        self.dependency = dependency
        self._failure_rate_threshold = failure_rate_threshold
        self._window_size = sliding_window_size
        self._minimum_calls = minimum_calls
        self._open_duration_seconds = open_duration_seconds
        self._half_open_max_calls = half_open_max_calls
        self._enabled = enabled
        self._monotonic = monotonic
        self._failure_predicate = failure_predicate or (lambda _: True)
        self._success_predicate = success_predicate or (lambda _: True)
        self._lock = asyncio.Lock()
        self._state = CircuitState.CLOSED
        self._outcomes: deque[bool] = deque(maxlen=sliding_window_size)
        self._open_until = 0.0
        self._half_open_started = 0
        self._half_open_inflight = 0
        self._half_open_successes = 0
        self._generation = 0
        self._calls = 0
        self._successes = 0
        self._failures = 0
        self._rejected_calls = 0
        self._recovery_transitions = 0

    @property
    def enabled(self) -> bool:
        return self._enabled

    async def call(self, operation: Callable[[], Awaitable[T]]) -> T:
        if not self._enabled:
            return await operation()

        permit = await self._acquire()
        if permit is None:
            now = self._monotonic()
            async with self._lock:
                retry_after = max(0.0, self._open_until - now)
                self._rejected_calls += 1
            raise CircuitBreakerOpenError(self.dependency, retry_after)

        try:
            result = await operation()
        except asyncio.CancelledError:
            await self._release_cancelled(permit)
            raise
        except Exception as exc:
            failed = self._failure_predicate(exc)
            await self._complete(permit, failed)
            raise

        failed = not self._success_predicate(result)
        await self._complete(permit, failed)
        return result

    async def snapshot(self) -> CircuitBreakerSnapshot:
        async with self._lock:
            self._refresh_open_state_locked(self._monotonic())
            failure_count = sum(not succeeded for succeeded in self._outcomes)
            window_calls = len(self._outcomes)
            failure_rate = (
                failure_count * 100.0 / window_calls if window_calls else 0.0
            )
            return CircuitBreakerSnapshot(
                dependency=self.dependency,
                state=self._state,
                calls=self._calls,
                successes=self._successes,
                failures=self._failures,
                rejected_calls=self._rejected_calls,
                failure_rate_percent=round(failure_rate, 2),
                window_calls=window_calls,
                open_remaining_seconds=round(
                    max(0.0, self._open_until - self._monotonic())
                    if self._state is CircuitState.OPEN
                    else 0.0,
                    3,
                ),
                recovery_transitions=self._recovery_transitions,
                enabled=self._enabled,
            )

    async def _acquire(self) -> str | None:
        async with self._lock:
            now = self._monotonic()
            self._refresh_open_state_locked(now)
            if self._state is CircuitState.OPEN:
                return None
            if self._state is CircuitState.HALF_OPEN:
                if (
                    self._half_open_started >= self._half_open_max_calls
                    or self._half_open_inflight >= self._half_open_max_calls
                ):
                    return None
                self._half_open_started += 1
                self._half_open_inflight += 1
                self._calls += 1
                return f"half:{self._generation}"
            self._calls += 1
            return f"closed:{self._generation}"

    async def _complete(self, permit: str, failed: bool) -> None:
        async with self._lock:
            if permit.startswith("closed:"):
                generation = int(permit.split(":", 1)[1])
                if (
                    self._state is not CircuitState.CLOSED
                    or generation != self._generation
                ):
                    return
                if failed:
                    self._failures += 1
                else:
                    self._successes += 1
                self._outcomes.append(not failed)
                self._open_if_threshold_reached_locked()
                return

            generation = int(permit.split(":", 1)[1])
            if (
                self._state is not CircuitState.HALF_OPEN
                or generation != self._generation
            ):
                return
            self._half_open_inflight = max(0, self._half_open_inflight - 1)
            if failed:
                self._failures += 1
                self._transition_to_open_locked(self._monotonic())
                return
            self._successes += 1
            self._half_open_successes += 1
            if (
                self._half_open_successes >= self._half_open_max_calls
                and self._half_open_inflight == 0
            ):
                self._state = CircuitState.CLOSED
                self._outcomes.clear()
                self._half_open_started = 0
                self._half_open_successes = 0
                self._generation += 1
                self._recovery_transitions += 1

    async def _release_cancelled(self, permit: str) -> None:
        if not permit.startswith("half:"):
            return
        async with self._lock:
            generation = int(permit.split(":", 1)[1])
            if (
                self._state is CircuitState.HALF_OPEN
                and generation == self._generation
            ):
                self._half_open_inflight = max(0, self._half_open_inflight - 1)
                self._half_open_started = max(0, self._half_open_started - 1)

    def _refresh_open_state_locked(self, now: float) -> None:
        if self._state is CircuitState.OPEN and now >= self._open_until:
            self._state = CircuitState.HALF_OPEN
            self._half_open_started = 0
            self._half_open_inflight = 0
            self._half_open_successes = 0
            self._generation += 1

    def _open_if_threshold_reached_locked(self) -> None:
        if len(self._outcomes) < self._minimum_calls:
            return
        failure_rate = (
            sum(not succeeded for succeeded in self._outcomes)
            * 100.0
            / len(self._outcomes)
        )
        if failure_rate >= self._failure_rate_threshold:
            self._transition_to_open_locked(self._monotonic())

    def _transition_to_open_locked(self, now: float) -> None:
        self._state = CircuitState.OPEN
        self._open_until = now + self._open_duration_seconds
        self._half_open_started = 0
        self._half_open_inflight = 0
        self._half_open_successes = 0
        self._generation += 1
