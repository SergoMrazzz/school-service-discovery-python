from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from school_discovery.app import create_app
from school_discovery.config import Settings
from school_discovery.consul import ConsulClient


def registry_entry(instance_id: str, port: int, status: str = "passing") -> dict:
    return {
        "Service": {
            "ID": instance_id,
            "Service": "student-service",
            "Address": "127.0.0.1",
            "Port": port,
        },
        "Checks": [{"Status": status}],
    }


def clients(
    registry: list[dict],
    downstream: Callable[[httpx.Request], httpx.Response] | None = None,
) -> tuple[ConsulClient, httpx.AsyncClient, list[httpx.Request]]:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path == "/v1/health/service/student-service":
            return httpx.Response(200, json=registry)
        if request.url.path == "/v1/agent/service/deregister/grade-instance":
            return httpx.Response(200)
        if downstream is not None:
            return downstream(request)
        return httpx.Response(404)

    consul_http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            downstream or (lambda request: httpx.Response(404))
        )
    )
    return consul, service_http, requests


def test_discovery_returns_multiple_healthy_instances_only() -> None:
    registry = [
        registry_entry("student-b", 8102),
        registry_entry("student-unhealthy", 8103, "critical"),
        registry_entry("student-a", 8101),
    ]
    consul, service_http, requests = clients(registry)

    try:
        instances = asyncio.run(consul.discover_healthy_instances("student-service"))
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul._client.aclose())

    assert [item.service_id for item in instances] == ["student-b", "student-a"]
    assert all(item.port != 0 for item in instances)
    assert requests[0].url.params["passing"] == "true"


@pytest.mark.parametrize(
    "registry",
    [
        [],
        [registry_entry("student-unhealthy", 8103, "critical")],
    ],
)
def test_grade_endpoint_returns_503_when_no_healthy_instances(
    registry: list[dict],
) -> None:
    consul, service_http, _ = clients(registry)
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul._client.aclose())

    assert response.status_code == 503


def test_consul_connection_failure_returns_503() -> None:
    def failing_registry(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500, request=request)

    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(failing_registry)
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 503
    assert "discovery failed" in response.json()["detail"]


def test_consul_timeout_returns_503() -> None:
    def timeout_registry(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectTimeout("Consul timed out", request=request)

    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(timeout_registry)
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 503
    assert "discovery failed" in response.json()["detail"]


def test_malformed_consul_registry_returns_503() -> None:
    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=[{"Service": {}}])
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(404))
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 503


def test_registry_outage_preserves_health_and_recovers() -> None:
    registry_online = True
    registry = [registry_entry("student-recovered", 8104)]

    def consul_handler(request: httpx.Request) -> httpx.Response:
        if not registry_online:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=registry)

    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(consul_handler)
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "service_name": "student-service",
                    "instance_id": "student-recovered",
                    "listening_port": 8104,
                },
            )
        )
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            assert client.get("/health").status_code == 200
            assert client.get("/api/grades/student-service").status_code == 200
            registry_online = False
            assert client.get("/health").status_code == 200
            outage_response = client.get("/api/grades/student-service")
            assert outage_response.status_code == 503
            registry_online = True
            recovered_response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert recovered_response.status_code == 200
    assert recovered_response.json()["selectedInstanceId"] == "student-recovered"


def test_recovered_instance_joins_discovery_and_round_robin() -> None:
    registry = [registry_entry("student-survivor", 8105)]

    def consul_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=registry)

    def downstream(request: httpx.Request) -> httpx.Response:
        port = request.url.port or 0
        instance_id = {
            8105: "student-survivor",
            8106: "student-recovered",
        }[port]
        return httpx.Response(
            200,
            json={
                "service_name": "student-service",
                "instance_id": instance_id,
                "listening_port": port,
            },
        )

    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(consul_handler)
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(downstream)
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            first = client.get("/api/grades/student-service")
            registry.append(registry_entry("student-recovered", 8106))
            second = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert first.status_code == 200
    assert second.status_code == 200
    assert first.json()["healthyInstanceCount"] == 1
    assert second.json()["healthyInstanceCount"] == 2
    assert second.json()["selectedInstanceId"] == "student-recovered"


def test_downstream_timeout_retries_next_discovered_instance() -> None:
    registry = [registry_entry("student-a", 8101), registry_entry("student-b", 8102)]
    calls: list[int] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.port or 0)
        if request.url.port == 8101:
            raise httpx.ReadTimeout("student instance timed out", request=request)
        return httpx.Response(
            200,
            json={
                "service_name": "student-service",
                "instance_id": "student-b",
                "listening_port": 8102,
            },
        )

    consul, service_http, _ = clients(registry, downstream)
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul._client.aclose())

    assert response.status_code == 200
    assert response.json()["selectedInstanceId"] == "student-b"
    assert response.json()["selectedPort"] == 8102
    assert response.json()["healthyInstanceCount"] == 2
    assert calls == [8101, 8102]


def test_response_uses_metadata_from_actual_student_instance() -> None:
    registry = [registry_entry("registry-student-a", 8101)]
    consul, service_http, _ = clients(
        registry,
        lambda request: httpx.Response(
            200,
            json={
                "service_name": "student-service",
                "instance_id": "registry-student-a",
                "listening_port": 8101,
            },
        ),
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul._client.aclose())

    assert response.json() == {
        "caller": "grade-service",
        "target": "student-service",
        "selectedInstanceId": "registry-student-a",
        "selectedPort": 8101,
        "healthyInstanceCount": 1,
    }


def test_mismatched_downstream_metadata_is_not_fabricated() -> None:
    registry = [registry_entry("registry-student-a", 8101)]
    consul, service_http, _ = clients(
        registry,
        lambda request: httpx.Response(
            200,
            json={
                "service_name": "student-service",
                "instance_id": "different-instance",
                "listening_port": 8101,
            },
        ),
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul._client.aclose())

    assert response.status_code == 503


def test_cached_discovery_invalidates_stale_instance_and_fails_over() -> None:
    registry = [
        registry_entry("student-a-stale", 8101),
        registry_entry("student-b-healthy", 8102),
    ]
    consul_requests = 0

    def consul_handler(request: httpx.Request) -> httpx.Response:
        nonlocal consul_requests
        if request.url.path == "/v1/health/service/student-service":
            consul_requests += 1
            return httpx.Response(200, json=registry)
        return httpx.Response(200)

    def downstream(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8101:
            registry[:] = [registry_entry("student-b-healthy", 8102)]
            raise httpx.ConnectError("stale cached endpoint", request=request)
        return httpx.Response(
            200,
            json={
                "service_name": "student-service",
                "instance_id": "student-b-healthy",
                "listening_port": 8102,
            },
        )

    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(consul_handler)
    )
    consul = ConsulClient(
        "http://consul.test:8500",
        client=consul_http,
        discovery_cache_ttl_seconds=30,
    )
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(downstream)
    )
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            failed_instance_response = client.get(
                "/api/grades/student-service"
            )
            after_invalidation_response = client.get(
                "/api/grades/student-service"
            )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert failed_instance_response.status_code == 200
    assert failed_instance_response.json()["selectedInstanceId"] == (
        "student-b-healthy"
    )
    assert after_invalidation_response.status_code == 200
    assert after_invalidation_response.json()["selectedInstanceId"] == (
        "student-b-healthy"
    )
    assert consul_requests == 2
    assert consul.discovery_metrics()["cache_invalidations"] == 1
