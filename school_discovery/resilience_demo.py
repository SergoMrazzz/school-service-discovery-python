from __future__ import annotations

import argparse
import asyncio
import json
import time
from typing import Any

import httpx

from school_discovery.circuit_breaker import (
    AsyncCircuitBreaker,
    CircuitBreakerOpenError,
)
from school_discovery.fallback import LastKnownGoodCache
from school_discovery.retry import RetryPolicy
from school_discovery.services import SAMPLE_STUDENTS
from school_discovery.student_client import StudentServiceClientError


async def circuit_scenario() -> dict[str, Any]:
    now = [100.0]
    downstream_attempts = 0
    breaker = AsyncCircuitBreaker[bool](
        "demo-caller:student-service",
        failure_rate_threshold=50,
        sliding_window_size=4,
        minimum_calls=2,
        open_duration_seconds=3,
        half_open_max_calls=2,
        monotonic=lambda: now[0],
        failure_predicate=lambda exc: True,
    )

    async def unavailable() -> bool:
        nonlocal downstream_attempts
        downstream_attempts += 1
        raise httpx.ConnectError("simulated transient outage")

    states = [(await breaker.snapshot()).state.value]
    for _ in range(2):
        try:
            await breaker.call(unavailable)
        except httpx.ConnectError:
            pass
    states.append((await breaker.snapshot()).state.value)
    try:
        await breaker.call(unavailable)
    except CircuitBreakerOpenError:
        states.append("OPEN_REJECTED")

    now[0] += 3
    states.append((await breaker.snapshot()).state.value)
    await breaker.call(lambda: asyncio.sleep(0, result=True))
    await breaker.call(lambda: asyncio.sleep(0, result=True))
    snapshot = await breaker.snapshot()
    states.append(snapshot.state.value)

    assert states == ["CLOSED", "OPEN", "OPEN_REJECTED", "HALF_OPEN", "CLOSED"]
    assert downstream_attempts == 2
    return {
        "result": "PASS",
        "state_transitions": states,
        "downstream_attempts": downstream_attempts,
        "rejected_calls": snapshot.rejected_calls,
        "recovery_transitions": snapshot.recovery_transitions,
    }


async def retry_scenario() -> dict[str, Any]:
    delays: list[float] = []
    enabled_latencies: list[float] = []
    disabled_latencies: list[float] = []
    enabled_successes = 0
    disabled_successes = 0

    async def record_sleep(delay: float) -> None:
        delays.append(delay)
        await asyncio.sleep(delay)

    enabled_policy = RetryPolicy(
        max_attempts=3,
        initial_delay_seconds=0.2,
        backoff_multiplier=2,
        max_delay_seconds=2,
        operation_timeout_seconds=10,
        sleep=record_sleep,
    )

    for _ in range(3):
        attempts_for_operation = 0

        async def recovers() -> dict[str, str]:
            nonlocal attempts_for_operation
            attempts_for_operation += 1
            if attempts_for_operation < 3:
                raise httpx.ConnectError("simulated temporary failure")
            return {"status": "recovered"}

        started = time.perf_counter_ns()
        await enabled_policy.execute(
            recovers,
            should_retry=lambda exc: isinstance(exc, httpx.TransportError),
        )
        enabled_latencies.append(
            (time.perf_counter_ns() - started) / 1_000_000
        )
        enabled_successes += 1

    disabled_policy = RetryPolicy(
        max_attempts=3,
        initial_delay_seconds=0,
        max_delay_seconds=0,
        enabled=False,
    )

    disabled_failures = 0
    for _ in range(3):
        async def remains_unavailable() -> None:
            raise httpx.ConnectError("simulated outage")

        started = time.perf_counter_ns()
        try:
            await disabled_policy.execute(
                remains_unavailable,
                should_retry=lambda exc: isinstance(exc, httpx.TransportError),
            )
            disabled_successes += 1
        except httpx.ConnectError:
            disabled_failures += 1
        disabled_latencies.append(
            (time.perf_counter_ns() - started) / 1_000_000
        )

    enabled_stats = await enabled_policy.snapshot()
    disabled_stats = await disabled_policy.snapshot()
    assert delays == [0.2, 0.4] * 3
    assert enabled_successes == 3
    assert disabled_successes == 0
    assert disabled_failures == 3
    return {
        "result": "PASS",
        "enabled": {
            "attempts": enabled_stats.attempts,
            "retry_attempts": enabled_stats.retry_attempts,
            "retry_successes": enabled_stats.retry_successes,
            "backoff_seconds": delays,
            "logical_operations": len(enabled_latencies),
            "success_rate_percent": round(
                enabled_successes * 100 / len(enabled_latencies), 2
            ),
            "average_latency_ms": round(
                sum(enabled_latencies) / len(enabled_latencies), 3
            ),
            "p95_latency_ms": round(_percentile95(enabled_latencies), 3),
        },
        "disabled": {
            "attempts": disabled_stats.attempts,
            "logical_operations": len(disabled_latencies),
            "success_rate_percent": round(
                disabled_successes * 100 / len(disabled_latencies), 2
            ),
            "failures": disabled_failures,
            "average_latency_ms": round(
                sum(disabled_latencies) / len(disabled_latencies), 3
            ),
            "p95_latency_ms": round(_percentile95(disabled_latencies), 3),
        },
        "scenario": (
            "three deterministic mocked logical calls per mode; "
            "retry mode recovers after two connection failures; real asyncio backoff"
        ),
    }


def _percentile95(values: list[float]) -> float:
    ordered = sorted(values)
    return ordered[max(0, (95 * len(ordered) + 99) // 100 - 1)]


async def fallback_scenario() -> dict[str, Any]:
    cache: LastKnownGoodCache[Any] = LastKnownGoodCache(
        ttl_seconds=30,
        max_entries=16,
    )
    source_student = SAMPLE_STUDENTS[1].model_copy(deep=True)
    await cache.put((source_student.student_id, source_student.class_name), source_student)

    simulated_upstream_status = 503
    try:
        raise StudentServiceClientError("simulated service unavailable", 503)
    except StudentServiceClientError:
        cached = await cache.get((source_student.student_id, source_student.class_name))
        if cached is None:
            raise
        response = {
            "degraded": True,
            "fallback_used": True,
            "source": "last_known_good",
            "reason": "student_service_unavailable",
            "cache_age_seconds": round(cached.age_seconds, 3),
            "student": cached.value.model_dump(mode="json"),
        }

    assert response["fallback_used"] is True
    assert response["student"]["student_id"] == source_student.student_id
    return {
        "result": "PASS",
        "http_status": 200,
        "fallback": response,
        "simulated_upstream_status": simulated_upstream_status,
        "source_data": "previous successful typed sample response",
    }


async def run_scenario(name: str) -> dict[str, Any]:
    if name == "circuit":
        return await circuit_scenario()
    if name == "retry":
        return await retry_scenario()
    if name == "fallback":
        return await fallback_scenario()
    return {
        "circuit_breaker": await circuit_scenario(),
        "retry": await retry_scenario(),
        "fallback": await fallback_scenario(),
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run deterministic in-process Zadanie 4 resilience demonstrations."
    )
    parser.add_argument(
        "--scenario",
        choices=("circuit", "retry", "fallback", "all"),
        default="all",
    )
    args = parser.parse_args()
    result = asyncio.run(run_scenario(args.scenario))
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
