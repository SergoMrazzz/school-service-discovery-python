from __future__ import annotations

import asyncio

import pytest

from school_discovery.circuit_breaker import (
    AsyncCircuitBreaker,
    CircuitBreakerOpenError,
    CircuitState,
)


def build_breaker(
    *,
    now: list[float] | None = None,
    half_open_max_calls: int = 2,
    enabled: bool = True,
    failure_predicate=None,
    failure_rate_threshold: float = 50,
) -> AsyncCircuitBreaker[object]:
    clock = now if now is not None else [100.0]
    return AsyncCircuitBreaker(
        "caller:dependency",
        failure_rate_threshold=failure_rate_threshold,
        sliding_window_size=4,
        minimum_calls=2,
        open_duration_seconds=5,
        half_open_max_calls=half_open_max_calls,
        enabled=enabled,
        monotonic=lambda: clock[0],
        failure_predicate=failure_predicate,
    )


@pytest.mark.asyncio
async def test_closed_state_records_failure_rate_over_sliding_window() -> None:
    breaker = build_breaker(failure_rate_threshold=75)
    await breaker.call(lambda: asyncio.sleep(0, result="ok"))
    with pytest.raises(RuntimeError):
        await breaker.call(failing_operation)

    snapshot = await breaker.snapshot()
    assert snapshot.state is CircuitState.CLOSED
    assert snapshot.window_calls == 2
    assert snapshot.failure_rate_percent == 50
    assert snapshot.successes == 1
    assert snapshot.failures == 1


async def failing_operation() -> object:
    raise RuntimeError("downstream failure")


@pytest.mark.asyncio
async def test_failure_threshold_opens_and_rejects_without_calling_dependency() -> None:
    breaker = build_breaker()
    calls = 0

    async def fail() -> object:
        nonlocal calls
        calls += 1
        raise RuntimeError("failure")

    with pytest.raises(RuntimeError):
        await breaker.call(fail)
    with pytest.raises(RuntimeError):
        await breaker.call(fail)

    with pytest.raises(CircuitBreakerOpenError) as raised:
        await breaker.call(fail)
    snapshot = await breaker.snapshot()

    assert calls == 2
    assert raised.value.dependency == "caller:dependency"
    assert snapshot.state is CircuitState.OPEN
    assert snapshot.rejected_calls == 1
    assert snapshot.failures == 2


@pytest.mark.asyncio
async def test_open_timeout_transitions_to_half_open_and_success_recovers() -> None:
    now = [50.0]
    breaker = build_breaker(now=now, half_open_max_calls=2)
    with pytest.raises(RuntimeError):
        await breaker.call(failing_operation)
    with pytest.raises(RuntimeError):
        await breaker.call(failing_operation)

    now[0] += 5.0
    assert (await breaker.snapshot()).state is CircuitState.HALF_OPEN
    await breaker.call(lambda: asyncio.sleep(0, result="probe-1"))
    assert (await breaker.snapshot()).state is CircuitState.HALF_OPEN
    await breaker.call(lambda: asyncio.sleep(0, result="probe-2"))

    snapshot = await breaker.snapshot()
    assert snapshot.state is CircuitState.CLOSED
    assert snapshot.recovery_transitions == 1
    assert snapshot.open_remaining_seconds == 0


@pytest.mark.asyncio
async def test_failed_half_open_probe_reopens_circuit() -> None:
    now = [0.0]
    breaker = build_breaker(now=now)
    with pytest.raises(RuntimeError):
        await breaker.call(failing_operation)
    with pytest.raises(RuntimeError):
        await breaker.call(failing_operation)
    now[0] = 5.0

    with pytest.raises(RuntimeError):
        await breaker.call(failing_operation)
    snapshot = await breaker.snapshot()

    assert snapshot.state is CircuitState.OPEN
    assert snapshot.open_remaining_seconds == 5.0


@pytest.mark.asyncio
async def test_half_open_probe_limit_rejects_excess_concurrency() -> None:
    now = [0.0]
    breaker = build_breaker(now=now, half_open_max_calls=2)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call(failing_operation)
    now[0] = 5.0
    entered = 0
    release = asyncio.Event()

    async def probe() -> str:
        nonlocal entered
        entered += 1
        await release.wait()
        return "ok"

    first = asyncio.create_task(breaker.call(probe))
    second = asyncio.create_task(breaker.call(probe))
    while entered < 2:
        await asyncio.sleep(0)
    with pytest.raises(CircuitBreakerOpenError):
        await breaker.call(probe)
    release.set()
    await asyncio.gather(first, second)

    assert entered == 2
    assert (await breaker.snapshot()).state is CircuitState.CLOSED


@pytest.mark.asyncio
async def test_concurrent_closed_calls_are_counted_without_races() -> None:
    breaker = AsyncCircuitBreaker(
        "concurrent",
        failure_rate_threshold=100,
        sliding_window_size=100,
        minimum_calls=100,
    )
    await asyncio.gather(
        *(breaker.call(lambda: asyncio.sleep(0, result=True)) for _ in range(50))
    )
    snapshot = await breaker.snapshot()
    assert snapshot.calls == 50
    assert snapshot.successes == 50
    assert snapshot.failure_rate_percent == 0
    assert snapshot.state is CircuitState.CLOSED


@pytest.mark.asyncio
async def test_application_errors_can_be_excluded_from_failure_rate() -> None:
    breaker = build_breaker(
        failure_predicate=lambda exc: getattr(exc, "status_code", 500) >= 500
    )

    async def client_error() -> object:
        error = RuntimeError("not found")
        error.status_code = 404
        raise error

    for _ in range(3):
        with pytest.raises(RuntimeError):
            await breaker.call(client_error)
    snapshot = await breaker.snapshot()
    assert snapshot.state is CircuitState.CLOSED
    assert snapshot.failures == 0
    assert snapshot.successes == 3
    assert snapshot.window_calls == 3
    assert snapshot.failure_rate_percent == 0


@pytest.mark.asyncio
async def test_http_500_and_503_are_classified_as_failures() -> None:
    breaker = build_breaker(
        failure_predicate=lambda exc: getattr(exc, "status_code", 500) >= 500
    )

    async def server_error(status_code: int) -> object:
        error = RuntimeError("server error")
        error.status_code = status_code
        raise error

    for code in (500, 503):
        with pytest.raises(RuntimeError):
            await breaker.call(lambda: server_error(code))
    assert (await breaker.snapshot()).state is CircuitState.OPEN


@pytest.mark.asyncio
async def test_breakers_are_isolated_per_dependency() -> None:
    first = build_breaker()
    second = AsyncCircuitBreaker(
        "another-dependency",
        failure_rate_threshold=50,
        sliding_window_size=4,
        minimum_calls=2,
    )
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await first.call(failing_operation)
    await second.call(lambda: asyncio.sleep(0, result=True))

    assert (await first.snapshot()).state is CircuitState.OPEN
    assert (await second.snapshot()).state is CircuitState.CLOSED


@pytest.mark.asyncio
async def test_disabled_breaker_does_not_reject_or_change_state() -> None:
    breaker = build_breaker(enabled=False)
    calls = 0

    async def fail() -> None:
        nonlocal calls
        calls += 1
        raise RuntimeError("failure")

    for _ in range(4):
        with pytest.raises(RuntimeError):
            await breaker.call(fail)
    snapshot = await breaker.snapshot()
    assert calls == 4
    assert snapshot.enabled is False
    assert snapshot.state is CircuitState.CLOSED
    assert snapshot.calls == 0


@pytest.mark.asyncio
async def test_cancelled_half_open_probe_releases_its_permit() -> None:
    now = [0.0]
    breaker = build_breaker(now=now)
    for _ in range(2):
        with pytest.raises(RuntimeError):
            await breaker.call(failing_operation)
    now[0] = 5.0
    entered = asyncio.Event()

    async def blocked_probe() -> object:
        entered.set()
        await asyncio.Event().wait()

    task = asyncio.create_task(breaker.call(blocked_probe))
    await entered.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task

    await breaker.call(lambda: asyncio.sleep(0, result=True))
    await breaker.call(lambda: asyncio.sleep(0, result=True))
    assert (await breaker.snapshot()).state is CircuitState.CLOSED
