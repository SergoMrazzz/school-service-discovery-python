from __future__ import annotations

import asyncio

import httpx
import pytest

from school_discovery.consul import ConsulClient, ConsulError, ServiceInstance
from school_discovery.health_monitor import (
    FailureDetectionTimeout,
    wait_until_instance_unhealthy,
)


def registry_entry(instance_id: str, port: int) -> dict:
    return {
        "Service": {
            "ID": instance_id,
            "Service": "student-service",
            "Address": "127.0.0.1",
            "Port": port,
        },
        "Checks": [{"Status": "passing"}],
    }


@pytest.mark.asyncio
async def test_failure_detection_waits_for_exclusion_and_counts_survivors() -> None:
    responses = [
        [registry_entry("student-failed", 8001), registry_entry("student-live", 8002)],
        [registry_entry("student-live", 8002)],
    ]

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=responses.pop(0))

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        result = await wait_until_instance_unhealthy(
            consul,
            "student-service",
            "student-failed",
            timeout_seconds=1,
            poll_interval_seconds=0.001,
        )
    finally:
        await http_client.aclose()

    assert result.instance_id == "student-failed"
    assert result.remaining_healthy_instances == 1
    assert result.elapsed_seconds >= 0


@pytest.mark.asyncio
async def test_failure_detection_times_out_when_instance_stays_healthy() -> None:
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=[registry_entry("student-still-healthy", 8001)],
            )
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        with pytest.raises(FailureDetectionTimeout, match="remained healthy"):
            await wait_until_instance_unhealthy(
                consul,
                "student-service",
                "student-still-healthy",
                timeout_seconds=0.01,
                poll_interval_seconds=0.002,
            )
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_registry_recovery_restores_healthy_discovery() -> None:
    registry_online = False

    def handler(request: httpx.Request) -> httpx.Response:
        if not registry_online:
            return httpx.Response(503, request=request)
        return httpx.Response(
            200,
            json=[registry_entry("student-recovered", 8003)],
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        with pytest.raises(ConsulError):
            await consul.discover_healthy_instances("student-service")
        registry_online = True
        recovered = await consul.discover_healthy_instances("student-service")
    finally:
        await http_client.aclose()

    assert recovered == [
        ServiceInstance(
            service_id="student-recovered",
            service_name="student-service",
            address="127.0.0.1",
            port=8003,
        )
    ]
