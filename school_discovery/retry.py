from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import TypeVar


T = TypeVar("T")


class RetryOperationTimeout(TimeoutError):
    """Raised when a retrying logical operation exceeds its total time budget."""


@dataclass(frozen=True)
class RetrySnapshot:
    operations: int
    attempts: int
    retry_attempts: int
    retry_successes: int
    retry_exhaustions: int


class RetryPolicy:
    """Bounded async retry policy; max_attempts includes the initial attempt."""

    def __init__(
        self,
        *,
        max_attempts: int = 3,
        initial_delay_seconds: float = 0.2,
        backoff_multiplier: float = 2.0,
        max_delay_seconds: float = 2.0,
        operation_timeout_seconds: float = 20.0,
        enabled: bool = True,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    ) -> None:
        if not 1 <= max_attempts <= 10:
            raise ValueError("max_attempts must be between 1 and 10")
        if not math.isfinite(initial_delay_seconds) or initial_delay_seconds < 0:
            raise ValueError("initial_delay_seconds must be finite and non-negative")
        if not math.isfinite(backoff_multiplier) or backoff_multiplier < 1:
            raise ValueError("backoff_multiplier must be finite and at least 1")
        if not math.isfinite(max_delay_seconds) or max_delay_seconds < 0:
            raise ValueError("max_delay_seconds must be finite and non-negative")
        if initial_delay_seconds > max_delay_seconds:
            raise ValueError("initial_delay_seconds cannot exceed max_delay_seconds")
        if (
            not math.isfinite(operation_timeout_seconds)
            or operation_timeout_seconds <= 0
        ):
            raise ValueError("operation_timeout_seconds must be finite and positive")

        self.max_attempts = max_attempts
        self.initial_delay_seconds = initial_delay_seconds
        self.backoff_multiplier = backoff_multiplier
        self.max_delay_seconds = max_delay_seconds
        self.operation_timeout_seconds = operation_timeout_seconds
        self.enabled = enabled
        self._monotonic = monotonic
        self._sleep = sleep
        self._lock = asyncio.Lock()
        self._operations = 0
        self._attempts = 0
        self._retry_attempts = 0
        self._retry_successes = 0
        self._retry_exhaustions = 0

    async def execute(
        self,
        operation: Callable[[], Awaitable[T]],
        *,
        should_retry: Callable[[Exception], bool],
        retry_safe: bool = True,
        enabled: bool | None = None,
    ) -> T:
        retries_enabled = self.enabled if enabled is None else enabled
        attempt_limit = self.max_attempts if retries_enabled and retry_safe else 1
        started = self._monotonic()
        timeout_context = asyncio.timeout(self.operation_timeout_seconds)
        retried = False
        last_error: Exception | None = None

        async with self._lock:
            self._operations += 1

        try:
            async with timeout_context:
                for attempt_index in range(attempt_limit):
                    async with self._lock:
                        self._attempts += 1
                        if attempt_index > 0:
                            self._retry_attempts += 1
                    try:
                        result = await operation()
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        last_error = exc
                        if (
                            attempt_index + 1 >= attempt_limit
                            or not should_retry(exc)
                        ):
                            if retried:
                                async with self._lock:
                                    self._retry_exhaustions += 1
                            raise

                        delay = self.delay_for_retry(attempt_index)
                        remaining = self.operation_timeout_seconds - (
                            self._monotonic() - started
                        )
                        if remaining <= delay:
                            async with self._lock:
                                self._retry_exhaustions += 1
                            raise
                        retried = True
                        await self._sleep(delay)
                        continue

                    if retried:
                        async with self._lock:
                            self._retry_successes += 1
                    return result
        except TimeoutError as exc:
            if timeout_context.expired():
                async with self._lock:
                    self._retry_exhaustions += 1
                raise RetryOperationTimeout(
                    "Logical operation exceeded its resilience time budget"
                ) from exc
            raise

        if last_error is not None:
            raise last_error
        raise RuntimeError("Retry policy completed without a result")

    def delay_for_retry(self, retry_index: int) -> float:
        if retry_index < 0:
            raise ValueError("retry_index must not be negative")
        delay = self.initial_delay_seconds * (
            self.backoff_multiplier**retry_index
        )
        return min(delay, self.max_delay_seconds)

    async def snapshot(self) -> RetrySnapshot:
        async with self._lock:
            return RetrySnapshot(
                operations=self._operations,
                attempts=self._attempts,
                retry_attempts=self._retry_attempts,
                retry_successes=self._retry_successes,
                retry_exhaustions=self._retry_exhaustions,
            )
