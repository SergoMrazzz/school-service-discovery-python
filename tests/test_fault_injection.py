from __future__ import annotations

import time

import httpx
import pytest

from school_discovery.fault_injection import (
    FaultAction,
    FaultStep,
    ScriptedFaultTransport,
)


@pytest.mark.asyncio
async def test_scripted_faults_cover_transient_status_recovery_and_default() -> None:
    transport = ScriptedFaultTransport(
        [
            FaultStep(status_code=503, payload={"detail": "temporary"}),
            FaultStep(status_code=500, payload={"detail": "persistent"}),
            FaultStep(status_code=200, payload={"recovered": True}),
        ]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        first = await client.get("http://test.local/")
        second = await client.get("http://test.local/")
        third = await client.get("http://test.local/")
        fourth = await client.get("http://test.local/")

    assert [first.status_code, second.status_code, third.status_code, fourth.status_code] == [
        503,
        500,
        200,
        200,
    ]
    assert first.json() == {"detail": "temporary"}
    assert third.json() == {"recovered": True}
    assert len(transport.requests) == 4


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("action", "exception_type"),
    [
        (FaultAction.CONNECT_ERROR, httpx.ConnectError),
        (FaultAction.READ_TIMEOUT, httpx.ReadTimeout),
    ],
)
async def test_scripted_fault_transport_raises_selected_connection_failures(
    action: FaultAction,
    exception_type: type[httpx.TransportError],
) -> None:
    transport = ScriptedFaultTransport([FaultStep(action=action)])
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        with pytest.raises(exception_type):
            await client.get("http://test.local/")


@pytest.mark.asyncio
async def test_scripted_delay_is_applied_before_response() -> None:
    transport = ScriptedFaultTransport(
        [FaultStep(delay_seconds=0.02, payload={"delayed": True})]
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        started = time.monotonic()
        response = await client.get("http://test.local/")
        elapsed = time.monotonic() - started

    assert response.json() == {"delayed": True}
    assert elapsed >= 0.02
