from __future__ import annotations

import asyncio

import httpx
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from school_discovery.app import create_app
from school_discovery.config import Settings
from school_discovery.consul import ConsulClient
from school_discovery.runner import bind_listener
from school_discovery.services import SERVICE_DEFINITIONS


@pytest.mark.parametrize("service_name", sorted(SERVICE_DEFINITIONS))
def test_each_service_exposes_health_info_and_example_data(
    service_name: str,
) -> None:
    app = create_app(Settings(_env_file=None, service_name=service_name))
    app.state.listening_port = 43127

    with TestClient(app) as client:
        health = client.get("/health")
        info = client.get("/info")
        example = client.get(SERVICE_DEFINITIONS[service_name].endpoint)

    assert health.status_code == 200
    assert health.json() == {"status": "ok"}
    assert info.status_code == 200
    assert info.json()["service_name"] == service_name
    assert info.json()["instance_id"].startswith(f"{service_name}-")
    assert info.json()["listening_port"] == 43127
    assert example.status_code == 200
    assert example.json()["service_name"] == service_name
    assert example.json()["example"] is True
    assert example.json()["items"]


def test_info_is_unavailable_until_listener_port_is_set() -> None:
    app = create_app(Settings(_env_file=None, service_name="grade-service"))

    with TestClient(app) as client:
        response = client.get("/info")

    assert response.status_code == 503


def test_development_metrics_are_disabled_by_default() -> None:
    app = create_app(Settings(_env_file=None, service_name="grade-service"))

    with TestClient(app) as client:
        response = client.get("/_internal/metrics/discovery")

    assert response.status_code == 404


def test_development_metrics_expose_only_aggregate_counters() -> None:
    app = create_app(
        Settings(
            _env_file=None,
            service_name="grade-service",
            enable_dev_metrics=True,
        )
    )

    with TestClient(app) as client:
        response = client.get("/_internal/metrics/discovery")

    assert response.status_code == 200
    assert response.json() == {
        "cache_hits": 0,
        "cache_misses": 0,
        "cache_refreshes": 0,
        "cache_invalidations": 0,
        "consul_discovery_requests": 0,
        "cache_hit_rate": 0.0,
    }


def test_each_instance_gets_a_unique_id_and_dynamic_port() -> None:
    first_app = create_app(Settings(_env_file=None, service_name="student-service"))
    second_app = create_app(Settings(_env_file=None, service_name="student-service"))
    first_socket, first_port = bind_listener("127.0.0.1", 0)
    second_socket, second_port = bind_listener("127.0.0.1", 0)
    try:
        assert first_app.state.instance_id != second_app.state.instance_id
        assert first_port > 0
        assert second_port > 0
        assert first_port != second_port
        assert first_socket.getsockname()[1] == first_port
        assert second_socket.getsockname()[1] == second_port
    finally:
        first_socket.close()
        second_socket.close()


def test_invalid_service_name_configuration_is_rejected() -> None:
    with pytest.raises(ValidationError, match="service_name"):
        Settings(_env_file=None, service_name="grade service")


def test_unknown_service_name_cannot_create_an_app() -> None:
    with pytest.raises(ValueError, match="Unsupported service name"):
        create_app(Settings(_env_file=None, service_name="library-service"))


def test_lifespan_deregisters_registered_instance() -> None:
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200)

    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul_client = ConsulClient("http://consul.test:8500", client=http_client)
    app = create_app(
        Settings(_env_file=None, service_name="fee-service"),
        consul_client=consul_client,
    )
    with TestClient(app):
        app.state.service_id = app.state.instance_id

    asyncio.run(http_client.aclose())

    assert len(requests) == 1
    assert requests[0].method == "PUT"
    assert requests[0].url.path == (
        f"/v1/agent/service/deregister/{app.state.instance_id}"
    )
