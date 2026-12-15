from __future__ import annotations

import asyncio

import httpx
import pytest

from school_discovery.retry import RetryOperationTimeout, RetryPolicy


@pytest.mark.asyncio
async def test_successful_first_attempt_has_no_retry() -> None:
    policy = RetryPolicy()
    calls = 0

    async def succeed() -> str:
        nonlocal calls
        calls += 1
        return "ok"

    result = await policy.execute(
        succeed,
        should_retry=lambda _: True,
    )
    snapshot = await policy.snapshot()

    assert result == "ok"
    assert calls == 1
    assert snapshot.attempts == 1
    assert snapshot.retry_attempts == 0
    assert snapshot.retry_successes == 0


@pytest.mark.asyncio
async def test_transient_failure_retries_then_succeeds_and_records_counts() -> None:
    policy = RetryPolicy(
        max_attempts=3,
        initial_delay_seconds=0,
        max_delay_seconds=0,
    )
    calls = 0

    async def recover() -> str:
        nonlocal calls
        calls += 1
        if calls < 2:
            raise httpx.ConnectError("connection lost")
        return "recovered"

    result = await policy.execute(
        recover,
        should_retry=lambda exc: isinstance(exc, httpx.TransportError),
    )
    snapshot = await policy.snapshot()

    assert result == "recovered"
    assert calls == 2
    assert snapshot.retry_attempts == 1
    assert snapshot.retry_successes == 1
    assert snapshot.retry_exhaustions == 0


@pytest.mark.asyncio
async def test_retry_exhaustion_respects_max_attempts() -> None:
    policy = RetryPolicy(
        max_attempts=3,
        initial_delay_seconds=0,
        max_delay_seconds=0,
    )
    calls = 0

    async def unavailable() -> None:
        nonlocal calls
        calls += 1
        raise httpx.ConnectError("offline")

    with pytest.raises(httpx.ConnectError):
        await policy.execute(
            unavailable,
            should_retry=lambda exc: isinstance(exc, httpx.TransportError),
        )
    snapshot = await policy.snapshot()

    assert calls == 3
    assert snapshot.attempts == 3
    assert snapshot.retry_attempts == 2
    assert snapshot.retry_exhaustions == 1


@pytest.mark.asyncio
async def test_exponential_backoff_and_maximum_delay() -> None:
    delays: list[float] = []

    async def fake_sleep(delay: float) -> None:
        delays.append(delay)

    policy = RetryPolicy(
        max_attempts=5,
        initial_delay_seconds=0.2,
        backoff_multiplier=2,
        max_delay_seconds=0.5,
        sleep=fake_sleep,
    )
    calls = 0

    async def unavailable() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("transient")

    with pytest.raises(RuntimeError):
        await policy.execute(unavailable, should_retry=lambda _: True)

    assert calls == 5
    assert delays == pytest.approx([0.2, 0.4, 0.5, 0.5])


@pytest.mark.asyncio
async def test_overall_timeout_budget_is_bounded() -> None:
    policy = RetryPolicy(
        max_attempts=3,
        initial_delay_seconds=0,
        max_delay_seconds=0,
        operation_timeout_seconds=0.01,
    )
    calls = 0

    async def too_slow() -> None:
        nonlocal calls
        calls += 1
        await asyncio.sleep(1)

    with pytest.raises(RetryOperationTimeout):
        await policy.execute(too_slow, should_retry=lambda _: True)
    assert calls == 1


@pytest.mark.asyncio
async def test_non_retryable_application_error_stops_immediately() -> None:
    policy = RetryPolicy(initial_delay_seconds=0, max_delay_seconds=0)
    calls = 0

    async def not_found() -> None:
        nonlocal calls
        calls += 1
        raise ValueError("404 not found")

    with pytest.raises(ValueError):
        await policy.execute(
            not_found,
            should_retry=lambda exc: not isinstance(exc, ValueError),
        )
    assert calls == 1


@pytest.mark.asyncio
async def test_retry_disabled_and_unsafe_post_have_one_attempt() -> None:
    policy = RetryPolicy(
        max_attempts=3,
        initial_delay_seconds=0,
        max_delay_seconds=0,
    )
    for options in ({"enabled": False}, {"retry_safe": False}):
        calls = 0

        async def fail() -> None:
            nonlocal calls
            calls += 1
            raise httpx.ConnectError("offline")

        with pytest.raises(httpx.ConnectError):
            await policy.execute(
                fail,
                should_retry=lambda exc: isinstance(exc, httpx.TransportError),
                **options,
            )
        assert calls == 1


@pytest.mark.asyncio
async def test_concurrent_operations_keep_independent_bounded_attempts() -> None:
    policy = RetryPolicy(
        max_attempts=2,
        initial_delay_seconds=0,
        max_delay_seconds=0,
    )
    total_calls = 0

    async def run_one_operation() -> bool:
        operation_calls = 0

        async def retry_once() -> bool:
            nonlocal operation_calls, total_calls
            operation_calls += 1
            total_calls += 1
            if operation_calls == 1:
                raise httpx.ConnectError("transient")
            return True

        return await policy.execute(
            retry_once,
            should_retry=lambda exc: isinstance(exc, httpx.TransportError),
        )

    results = await asyncio.gather(*(run_one_operation() for _ in range(10)))
    assert all(results)
    snapshot = await policy.snapshot()
    assert snapshot.operations == 10
    assert snapshot.attempts == 20
    assert snapshot.retry_successes == 10
