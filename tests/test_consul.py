from __future__ import annotations

import httpx
import pytest

from school_discovery.consul import (
    ConsulClient,
    ConsulError,
    create_instance_id,
)


@pytest.mark.asyncio
async def test_registration_payload_contains_http_health_check() -> None:
    payload = ConsulClient.registration_payload(
        "student-service", "student-service-123", "127.0.0.1", 43210
    )

    assert payload == {
        "ID": "student-service-123",
        "Name": "student-service",
        "Address": "127.0.0.1",
        "Port": 43210,
        "Check": {
            "HTTP": "http://127.0.0.1:43210/health",
            "Interval": "10s",
            "Timeout": "5s",
            "DeregisterCriticalServiceAfter": "5m",
        },
    }


def test_instance_ids_are_unique_and_include_service_name() -> None:
    first = create_instance_id("student-service")
    second = create_instance_id("student-service")

    assert first.startswith("student-service-")
    assert second.startswith("student-service-")
    assert first != second


@pytest.mark.asyncio
async def test_registration_uses_documented_consul_api() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient("http://consul.test:8500/", client=http_client)
    try:
        await consul.register_service(
            "student-service", "student-service-1", "127.0.0.1", 43120
        )
    finally:
        await http_client.aclose()

    assert requests[0].method == "PUT"
    assert str(requests[0].url) == "http://consul.test:8500/v1/agent/service/register"
    assert requests[0].read() == (
        b'{"ID":"student-service-1","Name":"student-service",'
        b'"Address":"127.0.0.1","Port":43120,"Check":{"HTTP":'
        b'"http://127.0.0.1:43120/health","Interval":"10s","Timeout":"5s",'
        b'"DeregisterCriticalServiceAfter":"5m"}}'
    )


@pytest.mark.asyncio
async def test_consul_http_error_is_reported() -> None:
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, request=request)
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        with pytest.raises(ConsulError, match="Consul request PUT"):
            await consul.deregister_service("student-1")
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_discovery_requests_passing_instances_and_maps_response() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(
            200,
            json=[
                {
                    "Service": {
                        "ID": "student-1",
                        "Service": "student-service",
                        "Address": "127.0.0.1",
                        "Port": 43210,
                    },
                    "Checks": [{"Status": "passing"}],
                }
            ],
        )

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        instances = await consul.discover_healthy_instances("student-service")
    finally:
        await http_client.aclose()

    assert requests[0].method == "GET"
    assert requests[0].url.path == "/v1/health/service/student-service"
    assert requests[0].url.params["passing"] == "true"
    assert len(instances) == 1
    assert instances[0].service_id == "student-1"
    assert instances[0].address == "127.0.0.1"
    assert instances[0].port == 43210


@pytest.mark.asyncio
async def test_deregistration_uses_instance_id_endpoint() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        await consul.deregister_service("student-service-abc")
    finally:
        await http_client.aclose()

    assert requests[0].method == "PUT"
    assert requests[0].url.path == "/v1/agent/service/deregister/student-service-abc"


@pytest.mark.asyncio
async def test_invalid_discovery_response_is_reported() -> None:
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json=[{}]))
    )
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        with pytest.raises(ConsulError, match="invalid health response"):
            await consul.discover_healthy_instances("student-service")
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_discovery_timeout_is_reported_as_consul_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("Consul timed out", request=request)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        with pytest.raises(ConsulError, match="Consul request GET"):
            await consul.discover_healthy_instances("student-service")
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_discovery_rejects_malformed_registry_fields() -> None:
    http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=[
                    {
                        "Service": {
                            "ID": "student-1",
                            "Service": "student-service",
                            "Address": "127.0.0.1",
                            "Port": "not-a-port",
                        },
                        "Checks": [{"Status": "passing"}],
                    }
                ],
            )
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=http_client)
    try:
        with pytest.raises(ConsulError, match="invalid health response"):
            await consul.discover_healthy_instances("student-service")
    finally:
        await http_client.aclose()
