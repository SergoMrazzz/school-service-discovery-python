from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from school_discovery.config import Settings
from school_discovery.consul import ConsulClient
from school_discovery.gateway import (
    GatewayMetrics,
    ProcessLocalRateLimiter,
    create_gateway_app,
)
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from school_discovery.tracing import configure_tracing

SERVICE_NAMES = (
    "student-service",
    "grade-service",
    "schedule-service",
    "attendance-service",
    "fee-service",
)


def registry_entry(service_name: str, instance_id: str, port: int) -> dict:
    return {
        "Service": {
            "ID": instance_id,
            "Service": service_name,
            "Address": "127.0.0.1",
            "Port": port,
        },
        "Checks": [{"Status": "passing"}],
    }


def make_gateway(
    downstream: Callable[[httpx.Request], httpx.Response],
    *,
    instances: dict[str, list[dict]] | None = None,
    cache_ttl: float = 0,
    rate_limit: int = 30,
    consul_status: int = 200,
    settings: Settings | None = None,
    tracing_runtime=None,
) -> tuple[
    object,
    httpx.AsyncClient,
    httpx.AsyncClient,
    list[httpx.Request],
    list[httpx.Request],
]:
    requests_to_consul: list[httpx.Request] = []
    requests_to_services: list[httpx.Request] = []
    service_instances = (
        instances
        if instances is not None
        else {
            name: [registry_entry(name, f"{name}-a", 8101)]
            for name in SERVICE_NAMES
        }
    )

    def consul_handler(request: httpx.Request) -> httpx.Response:
        requests_to_consul.append(request)
        if consul_status != 200:
            return httpx.Response(consul_status, request=request)
        service_name = request.url.path.rsplit("/", 1)[-1]
        return httpx.Response(
            200,
            json=service_instances.get(service_name, []),
            request=request,
        )

    def downstream_handler(request: httpx.Request) -> httpx.Response:
        requests_to_services.append(request)
        return downstream(request)

    consul_http = httpx.AsyncClient(transport=httpx.MockTransport(consul_handler))
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(downstream_handler)
    )
    consul = ConsulClient(
        "http://consul.test:8500",
        client=consul_http,
        discovery_cache_ttl_seconds=cache_ttl,
    )
    app = create_gateway_app(
        settings
        or Settings(
            _env_file=None,
            service_name="student-service",
            discovery_cache_ttl_seconds=cache_ttl,
            gateway_rate_limit_requests=rate_limit,
        ),
        consul_client=consul,
        service_http_client=service_http,
        tracing_runtime=tracing_runtime,
    )
    app.state.listening_port = 8080
    return app, consul_http, service_http, requests_to_consul, requests_to_services


@pytest.mark.parametrize(
    ("gateway_path", "service_name", "backend_path"),
    [
        ("/api/students/1", "student-service", "/api/students/1"),
        ("/api/grades/student/1", "grade-service", "/api/grades/student/1"),
        ("/api/schedule/lessons", "schedule-service", "/lessons"),
        ("/api/attendance", "attendance-service", "/attendance"),
        ("/api/fees", "fee-service", "/fees"),
    ],
)
def test_routes_to_all_services_and_preserves_backend_contracts(
    gateway_path: str,
    service_name: str,
    backend_path: str,
) -> None:
    app, consul_http, service_http, consul_requests, service_requests = make_gateway(
        lambda request: httpx.Response(200, json={"ok": True}, request=request)
    )
    try:
        with TestClient(app) as client:
            response = client.get(gateway_path)
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert service_requests[0].url.path == backend_path
    assert service_requests[0].url.port == 8101
    assert any(service_name in request.url.path for request in consul_requests)


def test_post_forwards_query_body_authorization_and_request_id() -> None:
    app, consul_http, service_http, _, service_requests = make_gateway(
        lambda request: httpx.Response(201, json={"created": True}, request=request)
    )
    try:
        with TestClient(app) as client:
            response = client.post(
                "/api/students/lookup?class_name=2A&class_name=3B",
                json={"student_id": 1},
                headers={
                    "Authorization": "Bearer test-secret",
                    "X-Request-ID": "trace-123",
                    "X-Forwarded-For": "203.0.113.8",
                },
            )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    upstream = service_requests[0]
    assert response.status_code == 201
    assert upstream.method == "POST"
    assert upstream.url.path == "/api/students/lookup"
    assert upstream.url.params.get_list("class_name") == ["2A", "3B"]
    assert upstream.read() == b'{"student_id":1}'
    assert upstream.headers["Authorization"] == "Bearer test-secret"
    assert upstream.headers["X-Request-ID"] == "trace-123"
    assert "X-Forwarded-For" not in upstream.headers
    assert response.headers["X-Request-ID"] == "trace-123"
    assert "X-Gateway-Duration-Ms" in response.headers


def test_gateway_propagates_w3c_context_and_keeps_request_id_distinct() -> None:
    exporter = InMemorySpanExporter()
    settings = Settings(
        _env_file=None,
        service_name="api-gateway",
        otel_tracing_enabled=True,
    )
    tracing = configure_tracing(
        settings,
        "api-gateway",
        "api-gateway-test",
        span_exporter=exporter,
    )
    app, consul_http, service_http, _, service_requests = make_gateway(
        lambda request: httpx.Response(200, json={"ok": True}, request=request),
        settings=settings,
        tracing_runtime=tracing,
    )
    trace_id = "4bf92f3577b34da6a3ce929d0e0e4736"
    request_id = "request-42"
    try:
        with TestClient(app) as client:
            response = client.get(
                "/api/students/17",
                headers={
                    "traceparent": (
                        f"00-{trace_id}-00f067aa0ba902b7-01"
                    ),
                    "tracestate": "vendor=value",
                    "X-Request-ID": request_id,
                },
            )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    downstream_traceparent = service_requests[0].headers["traceparent"]
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == request_id
    assert service_requests[0].headers["X-Request-ID"] == request_id
    assert downstream_traceparent.split("-")[1] == trace_id
    assert downstream_traceparent.split("-")[2] != "00f067aa0ba902b7"
    assert service_requests[0].headers["tracestate"] == "vendor=value"
    assert all(
        span.context.trace_id == int(trace_id, 16)
        for span in exporter.get_finished_spans()
    )


@pytest.mark.parametrize("status_code", [400, 404, 500])
def test_downstream_application_status_is_preserved(status_code: int) -> None:
    app, consul_http, service_http, _, _ = make_gateway(
        lambda request: httpx.Response(
            status_code,
            json={"detail": "application response"},
            headers={"X-Upstream-Result": "preserved"},
            request=request,
        )
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/students/1")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == status_code
    assert response.json() == {"detail": "application response"}
    assert response.headers["X-Upstream-Result"] == "preserved"


def test_invalid_upstream_json_returns_502_without_leaking_body() -> None:
    app, consul_http, service_http, _, _ = make_gateway(
        lambda request: httpx.Response(200, text="private invalid body", request=request)
    )
    try:
        with TestClient(app) as client:
            response = client.get("/api/students/1")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 502
    assert "private invalid body" not in response.text


def test_missing_instances_and_consul_failure_return_503() -> None:
    for service_instances, consul_status in [({}, 200), (None, 503)]:
        app, consul_http, service_http, _, service_requests = make_gateway(
            lambda request: httpx.Response(200, json={}, request=request),
            instances=service_instances,
            consul_status=consul_status,
        )
        try:
            with TestClient(app) as client:
                response = client.get("/api/students/1")
        finally:
            asyncio.run(service_http.aclose())
            asyncio.run(consul_http.aclose())

        assert response.status_code == 503
        assert service_requests == []


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (httpx.ConnectTimeout, 504),
        (httpx.ReadTimeout, 504),
        (httpx.PoolTimeout, 503),
    ],
)
def test_upstream_timeout_statuses(failure: type[httpx.TimeoutException], expected_status: int) -> None:
    def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise failure("mock timeout", request=request)

    app, consul_http, service_http, _, _ = make_gateway(timeout_handler)
    try:
        with TestClient(app) as client:
            response = client.get("/api/students/1")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == expected_status


def test_safe_get_retries_and_invalidates_discovery_cache() -> None:
    instances = {
        "student-service": [
            registry_entry("student-service", "student-b", 8102),
            registry_entry("student-service", "student-a", 8101),
        ]
    }

    def downstream(request: httpx.Request) -> httpx.Response:
        if request.url.port == 8101:
            raise httpx.ConnectError("unavailable", request=request)
        return httpx.Response(200, json={"selected": request.url.port}, request=request)

    app, consul_http, service_http, consul_requests, service_requests = make_gateway(
        downstream,
        instances=instances,
        cache_ttl=30,
    )
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            response = client.get("/api/students/1")
            metrics_response = client.get("/_internal/metrics")
        metrics = app.state.consul_client.discovery_metrics()
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 200
    assert response.json() == {"selected": 8102}
    assert [request.url.port for request in service_requests] == [8101, 8102]
    assert metrics["cache_invalidations"] == 1
    assert len(consul_requests) == 1
    gateway_metrics = metrics_response.json()
    assert gateway_metrics["downstream_failures"] == 1
    assert gateway_metrics["failover_attempts"] == 1
    assert gateway_metrics["load_balancer_selections"]["student-service"] == {
        "student-a": 1,
        "student-b": 1,
    }


def test_post_connection_failure_is_not_retried() -> None:
    instances = {
        "student-service": [
            registry_entry("student-service", "student-a", 8101),
            registry_entry("student-service", "student-b", 8102),
        ]
    }

    def fail(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("unavailable", request=request)

    app, consul_http, service_http, _, service_requests = make_gateway(
        fail,
        instances=instances,
    )
    try:
        with TestClient(app) as client:
            response = client.post("/api/students/lookup", json={"student_id": 1})
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 503
    assert len(service_requests) == 1


def test_round_robin_uses_both_instances_and_consul_cache() -> None:
    instances = {
        "student-service": [
            registry_entry("student-service", "student-b", 8102),
            registry_entry("student-service", "student-a", 8101),
        ]
    }
    app, consul_http, service_http, consul_requests, service_requests = make_gateway(
        lambda request: httpx.Response(
            200,
            json={"port": request.url.port},
            request=request,
        ),
        instances=instances,
        cache_ttl=30,
    )
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            responses = [client.get("/api/students/1") for _ in range(2)]
            metrics_response = client.get("/_internal/metrics")
        metrics = app.state.consul_client.discovery_metrics()
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert [response.json()["port"] for response in responses] == [8101, 8102]
    assert [request.url.port for request in service_requests] == [8101, 8102]
    assert len(consul_requests) == 1
    assert metrics["cache_hits"] == 1
    gateway_metrics = metrics_response.json()
    assert gateway_metrics["request_count"] == 2
    assert gateway_metrics["load_balancer_selections"]["student-service"] == {
        "student-a": 1,
        "student-b": 1,
    }


def test_gateway_metrics_track_status_latency_cache_and_failures() -> None:
    def downstream(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/500"):
            return httpx.Response(500, json={"detail": "upstream error"})
        if request.url.path.endswith("/404"):
            return httpx.Response(404, json={"detail": "not found"})
        return httpx.Response(200, json={"ok": True})

    app, consul_http, service_http, _, _ = make_gateway(
        downstream,
        cache_ttl=30,
    )
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            responses = [
                client.get("/api/students/1"),
                client.get("/api/students/404"),
                client.get("/api/students/500"),
            ]
            metrics_response = client.get(
                "/_internal/metrics",
                headers={"X-Forwarded-For": "203.0.113.9"},
            )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    metrics = metrics_response.json()
    assert [response.status_code for response in responses] == [200, 404, 500]
    assert metrics_response.status_code == 200
    assert metrics["request_count"] == 3
    assert metrics["http_status_distribution"] == {
        "200": 1,
        "404": 1,
        "500": 1,
    }
    assert metrics["average_request_duration_ms"] > 0
    assert metrics["p95_request_duration_ms"] > 0
    assert metrics["consul_discovery"]["cache_hits"] == 2
    assert metrics["consul_discovery"]["cache_misses"] == 1
    assert metrics["downstream_failures"] == 1


def test_gateway_metrics_are_hidden_from_non_loopback_clients() -> None:
    app, consul_http, service_http, _, _ = make_gateway(
        lambda request: httpx.Response(200, json={})
    )
    try:
        with TestClient(app, client=("203.0.113.9", 50000)) as client:
            response = client.get("/_internal/metrics")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 404


def test_gateway_retries_transient_get_without_changing_request_id() -> None:
    requests: list[httpx.Request] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            return httpx.Response(503, json={"detail": "try again"}, request=request)
        return httpx.Response(200, json={"ok": True}, request=request)

    app, consul_http, service_http, _, _ = make_gateway(
        downstream,
        settings=Settings(
            _env_file=None,
            service_name="student-service",
            retry_enabled=True,
            retry_max_attempts=3,
            retry_initial_delay_seconds=0,
            retry_max_delay_seconds=0,
            circuit_breaker_enabled=True,
        ),
    )
    try:
        with TestClient(app) as client:
            response = client.get(
                "/api/students/1",
                headers={"X-Request-ID": "retry-stable-id"},
            )
        retry_metrics = asyncio.run(
            app.state.retry_policies["student-service"].snapshot()
        )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 200
    assert response.json() == {"ok": True}
    assert len(requests) == 2
    assert [request.headers["X-Request-ID"] for request in requests] == [
        "retry-stable-id",
        "retry-stable-id",
    ]
    assert retry_metrics.retry_attempts == 1
    assert retry_metrics.retry_successes == 1


def test_gateway_counts_http500_as_breaker_failure_without_retry() -> None:
    requests: list[httpx.Request] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(500, json={"detail": "upstream failure"}, request=request)

    app, consul_http, service_http, _, _ = make_gateway(
        downstream,
        settings=Settings(
            _env_file=None,
            service_name="student-service",
            retry_enabled=True,
            retry_max_attempts=3,
            retry_initial_delay_seconds=0,
            retry_max_delay_seconds=0,
            circuit_breaker_enabled=True,
            circuit_breaker_minimum_calls=1,
            circuit_breaker_sliding_window_size=1,
            circuit_breaker_failure_rate_threshold=50,
        ),
    )
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            response = client.get("/api/students/1")
            metrics = client.get("/_internal/metrics/resilience").json()
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    breaker = metrics["circuit_breakers"]["student-service"]
    retry = metrics["retry_policies"]["student-service"]
    assert response.status_code == 500
    assert response.json() == {"detail": "upstream failure"}
    assert breaker["state"] == "OPEN"
    assert breaker["failures"] == 1
    assert retry["attempts"] == 1
    assert len(requests) == 1


def test_gateway_returns_explicit_last_known_good_fallback_for_get() -> None:
    should_fail = [False]

    def downstream(request: httpx.Request) -> httpx.Response:
        if should_fail[0]:
            raise httpx.ConnectError("simulated connection failure", request=request)
        return httpx.Response(
            200,
            json={"student_id": 1, "name": "real upstream record"},
            request=request,
        )

    app, consul_http, service_http, _, _ = make_gateway(
        downstream,
        settings=Settings(
            _env_file=None,
            service_name="student-service",
            retry_enabled=False,
            circuit_breaker_enabled=False,
            fallback_cache_ttl_seconds=30,
        ),
    )
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            original = client.get("/api/students/1")
            should_fail[0] = True
            degraded = client.get(
                "/api/students/1",
                headers={"X-Request-ID": "fallback-trace"},
            )
            metrics = client.get(
                "/_internal/metrics/resilience",
                headers={"X-Request-ID": "metrics-trace"},
            )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert original.status_code == 200
    assert degraded.status_code == 200
    fallback = degraded.json()
    assert fallback["degraded"] is True
    assert fallback["fallback_used"] is True
    assert fallback["source"] == "last_known_good"
    assert fallback["reason"] == "downstream_service_unavailable"
    assert fallback["cache_age_seconds"] >= 0
    assert fallback["request_id"] == "fallback-trace"
    assert fallback["data"] == {
        "student_id": 1,
        "name": "real upstream record",
    }
    assert degraded.headers["X-Request-ID"] == "fallback-trace"
    assert metrics.status_code == 200
    assert metrics.json()["fallback"]["activations"] == 1
    assert metrics.json()["fallback"]["reasons"] == {
        "downstream_service_unavailable": 1
    }


def test_gateway_breaker_opens_and_loopback_metrics_report_state() -> None:
    requests: list[httpx.Request] = []

    def unavailable(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        raise httpx.ConnectError("simulated outage", request=request)

    app, consul_http, service_http, _, _ = make_gateway(
        unavailable,
        settings=Settings(
            _env_file=None,
            service_name="student-service",
            retry_enabled=False,
            circuit_breaker_enabled=True,
            circuit_breaker_minimum_calls=1,
        ),
    )
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            first = client.get("/api/students/1")
            second = client.get("/api/students/1")
            metrics = client.get("/_internal/metrics/resilience")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    breaker = metrics.json()["circuit_breakers"]["student-service"]
    assert first.status_code == 503
    assert second.status_code == 503
    assert len(requests) == 1
    assert breaker["state"] == "OPEN"
    assert breaker["failures"] == 1
    assert breaker["rejected_calls"] == 1
    assert metrics.json()["retry_policies"]["student-service"]["attempts"] == 1


def test_gateway_does_not_fallback_over_http_404_or_500() -> None:
    mode = ["success"]

    def downstream(request: httpx.Request) -> httpx.Response:
        if mode[0] == "404":
            return httpx.Response(404, json={"detail": "missing"}, request=request)
        if mode[0] == "500":
            return httpx.Response(500, json={"detail": "application failure"}, request=request)
        return httpx.Response(200, json={"known": True}, request=request)

    app, consul_http, service_http, _, _ = make_gateway(
        downstream,
        settings=Settings(
            _env_file=None,
            service_name="student-service",
            retry_enabled=False,
            circuit_breaker_enabled=False,
        ),
    )
    try:
        with TestClient(app) as client:
            assert client.get("/api/students/1").status_code == 200
            mode[0] = "404"
            not_found = client.get("/api/students/1")
            mode[0] = "500"
            server_error = client.get("/api/students/1")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert not_found.status_code == 404
    assert not_found.json() == {"detail": "missing"}
    assert server_error.status_code == 500
    assert server_error.json() == {"detail": "application failure"}


def test_resilience_metrics_are_loopback_only() -> None:
    app, consul_http, service_http, _, _ = make_gateway(
        lambda request: httpx.Response(200, json={})
    )
    try:
        with TestClient(app, client=("203.0.113.12", 50000)) as client:
            response = client.get("/_internal/metrics/resilience")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 404


@pytest.mark.asyncio
async def test_gateway_metrics_bound_latency_samples_and_keep_cumulative_average() -> None:
    metrics = GatewayMetrics(latency_sample_limit=2)
    await metrics.record_request(200, 1.0)
    await metrics.record_request(500, 2.0)
    await metrics.record_request(200, 100.0)

    snapshot = await metrics.snapshot(
        consul_metrics={},
        rate_limit_requests=30,
        rate_limit_window_seconds=60,
    )

    assert snapshot["request_count"] == 3
    assert snapshot["latency_sample_count"] == 2
    assert snapshot["latency_sample_limit"] == 2
    assert snapshot["average_request_duration_ms"] == 34.333
    assert snapshot["p95_request_duration_ms"] == 100.0


def test_gateway_observes_registry_changes_without_stale_ttl() -> None:
    instances = {
        "student-service": [
            registry_entry("student-service", "student-a", 8101),
        ]
    }
    app, consul_http, service_http, consul_requests, service_requests = make_gateway(
        lambda request: httpx.Response(
            200,
            json={"selected_port": request.url.port},
            request=request,
        ),
        instances=instances,
    )
    try:
        with TestClient(app) as client:
            first = client.get("/api/students/1")
            instances["student-service"] = [
                registry_entry("student-service", "student-b", 8102),
            ]
            second = client.get("/api/students/1")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert [first.json()["selected_port"], second.json()["selected_port"]] == [
        8101,
        8102,
    ]
    assert [request.url.port for request in service_requests] == [8101, 8102]
    assert len(consul_requests) == 2


def test_rate_limit_retry_after_and_health_exemption() -> None:
    app, consul_http, service_http, _, _ = make_gateway(
        lambda request: httpx.Response(200, json={"ok": True}, request=request),
        rate_limit=2,
    )
    try:
        with TestClient(app) as client:
            first = client.get("/health")
            allowed = [client.get("/api/students/1") for _ in range(2)]
            limited = client.get(
                "/api/students/1",
                headers={"X-Forwarded-For": "198.51.100.12"},
            )
            health_after_limit = client.get("/health")
            info_after_limit = client.get("/info")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert first.status_code == health_after_limit.status_code == 200
    assert info_after_limit.status_code == 200
    assert all(response.status_code == 200 for response in allowed)
    assert limited.status_code == 429
    assert int(limited.headers["Retry-After"]) >= 1
    assert limited.headers["X-RateLimit-Limit"] == "2"
    assert limited.headers["X-RateLimit-Remaining"] == "0"


@pytest.mark.asyncio
async def test_rate_limiter_is_atomic_under_concurrent_requests() -> None:
    limiter = ProcessLocalRateLimiter(limit=7, window_seconds=60)
    decisions = await asyncio.gather(
        *(limiter.check("127.0.0.1") for _ in range(50))
    )

    assert sum(decision.allowed for decision in decisions) == 7
    assert all(
        decision.retry_after_seconds is not None
        for decision in decisions
        if not decision.allowed
    )


@pytest.mark.asyncio
async def test_rate_limiter_expires_entries_with_a_controllable_clock() -> None:
    now = [100.0]
    limiter = ProcessLocalRateLimiter(
        limit=2,
        window_seconds=10,
        monotonic=lambda: now[0],
    )

    assert (await limiter.check("client")).allowed
    assert (await limiter.check("client")).allowed
    limited = await limiter.check("client")
    assert not limited.allowed
    assert limited.retry_after_seconds == 10

    now[0] += 10.1
    recovered = await limiter.check("client")
    assert recovered.allowed
    assert recovered.remaining == 1


def test_health_is_independent_and_readiness_checks_consul() -> None:
    app, consul_http, service_http, consul_requests, _ = make_gateway(
        lambda request: httpx.Response(200, json={}),
        consul_status=503,
    )
    try:
        with TestClient(app) as client:
            health = client.get("/health")
            readiness = client.get("/ready")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert health.status_code == 200
    assert health.json() == {"status": "ok", "service": "api-gateway"}
    assert readiness.status_code == 503
    assert len(consul_requests) == 1


def test_owned_http_clients_are_closed_by_lifespan() -> None:
    app = create_gateway_app(
        Settings(_env_file=None, service_name="student-service")
    )
    with TestClient(app):
        service_http = app.state.service_http_client
        consul_http = app.state.consul_client._client
        assert not service_http.is_closed
        assert not consul_http.is_closed

    assert service_http.is_closed
    assert consul_http.is_closed
