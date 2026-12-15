from __future__ import annotations

import asyncio
from collections.abc import Callable

import httpx
import pytest
from fastapi.testclient import TestClient

from school_discovery.app import create_app
from school_discovery.config import Settings
from school_discovery.consul import ConsulClient
from school_discovery.load_balancer import RoundRobinLoadBalancer
from school_discovery.schemas import StudentLookupRequest, StudentResponse
from school_discovery.student_client import (
    StudentServiceClient,
    StudentServiceClientError,
)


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


def make_client(
    registry: list[dict],
    downstream: Callable[[httpx.Request], httpx.Response],
    *,
    cache_ttl: float = 0,
    settings: Settings | None = None,
) -> tuple[
    StudentServiceClient,
    ConsulClient,
    httpx.AsyncClient,
    httpx.AsyncClient,
    list[httpx.Request],
]:
    consul_requests: list[httpx.Request] = []
    downstream_requests: list[httpx.Request] = []

    def consul_handler(request: httpx.Request) -> httpx.Response:
        consul_requests.append(request)
        if request.url.path == "/v1/health/service/student-service":
            return httpx.Response(200, json=registry)
        return httpx.Response(200)

    def downstream_handler(request: httpx.Request) -> httpx.Response:
        downstream_requests.append(request)
        return downstream(request)

    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(consul_handler)
    )
    consul = ConsulClient(
        "http://consul.test:8500",
        client=consul_http,
        discovery_cache_ttl_seconds=cache_ttl,
    )
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(downstream_handler)
    )
    client = StudentServiceClient(
        consul,
        service_http,
        RoundRobinLoadBalancer(),
        settings=settings
        or Settings(
            _env_file=None,
            retry_enabled=False,
            circuit_breaker_enabled=False,
        ),
    )
    return client, consul, consul_http, service_http, downstream_requests


def student_response(
    student_id: int = 1,
    *,
    class_name: str = "2A",
) -> dict[str, object]:
    return {
        "student_id": student_id,
        "first_name": "Anna",
        "last_name": "Kowalska",
        "class_name": class_name,
        "example": True,
    }


@pytest.mark.asyncio
async def test_get_uses_discovery_path_query_and_typed_response() -> None:
    def downstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=student_response())

    client, _, consul_http, service_http, requests = make_client(
        [registry_entry("student-a", 8101)], downstream, cache_ttl=30
    )
    try:
        result = await client.get_student(
            student_id=1,
            class_name="2A",
            request_id="trace-abc",
        )
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert isinstance(result, StudentResponse)
    assert result.student_id == 1
    assert requests[0].method == "GET"
    assert requests[0].url.path == "/api/students/1"
    assert requests[0].url.params["class_name"] == "2A"
    assert requests[0].headers["X-Request-ID"] == "trace-abc"


@pytest.mark.asyncio
async def test_post_lookup_sends_typed_body_without_retry() -> None:
    def downstream(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=student_response())

    client, _, consul_http, service_http, requests = make_client(
        [registry_entry("student-a", 8101)], downstream
    )
    try:
        result = await client.lookup_student(
            StudentLookupRequest(student_id=1, class_name="2A"),
            request_id="trace-post",
        )
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert result.student_id == 1
    assert requests[0].method == "POST"
    assert requests[0].url.path == "/api/students/lookup"
    assert requests[0].read() == b'{"student_id":1,"class_name":"2A"}'
    assert requests[0].headers["X-Request-ID"] == "trace-post"


@pytest.mark.parametrize(
    ("status_code", "expected_status"),
    [(400, 400), (404, 404), (500, 500)],
)
@pytest.mark.asyncio
async def test_downstream_http_errors_map_to_safe_status_codes(
    status_code: int,
    expected_status: int,
) -> None:
    client, _, consul_http, service_http, requests = make_client(
        [registry_entry("student-a", 8101)],
        lambda request: httpx.Response(status_code),
    )
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.get_student(1)
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == expected_status
    assert "HTTP" in str(raised.value)


@pytest.mark.parametrize(
    ("failure", "expected_status"),
    [
        (httpx.ConnectTimeout, 503),
        (httpx.ReadTimeout, 504),
        (httpx.PoolTimeout, 503),
    ],
)
@pytest.mark.asyncio
async def test_httpx_timeouts_are_bounded_and_mapped(
    failure: type[httpx.TimeoutException],
    expected_status: int,
) -> None:
    def downstream(request: httpx.Request) -> httpx.Response:
        raise failure("mock timeout", request=request)

    client, _, consul_http, service_http, _ = make_client(
        [registry_entry("student-a", 8101)], downstream
    )
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.get_student(1)
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == expected_status


@pytest.mark.asyncio
async def test_connection_failure_retries_get_on_next_round_robin_instance() -> None:
    calls: list[int] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.port or 0)
        if request.url.port == 8101:
            raise httpx.ConnectError("instance is unreachable", request=request)
        return httpx.Response(200, json=student_response())

    client, consul, consul_http, service_http, _ = make_client(
        [
            registry_entry("student-b", 8102),
            registry_entry("student-a", 8101),
        ],
        downstream,
        cache_ttl=30,
    )
    try:
        result = await client.get_student(1)
        metrics = consul.discovery_metrics()
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert result.student_id == 1
    assert calls == [8101, 8102]
    assert metrics["cache_invalidations"] == 1


@pytest.mark.asyncio
async def test_retry_policy_retries_transient_get_and_preserves_request_id() -> None:
    calls: list[httpx.Request] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if len(calls) == 1:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=student_response(), request=request)

    client, _, consul_http, service_http, _ = make_client(
        [registry_entry("student-a", 8101)],
        downstream,
        settings=Settings(
            _env_file=None,
            retry_enabled=True,
            retry_max_attempts=3,
            retry_initial_delay_seconds=0,
            retry_max_delay_seconds=0,
            circuit_breaker_enabled=False,
        ),
    )
    try:
        result = await client.get_student(1, request_id="stable-trace")
        retry_metrics = await client.retry_policy.snapshot()
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert result.student_id == 1
    assert len(calls) == 2
    assert [request.headers["X-Request-ID"] for request in calls] == [
        "stable-trace",
        "stable-trace",
    ]
    assert retry_metrics.retry_attempts == 1
    assert retry_metrics.retry_successes == 1


@pytest.mark.asyncio
async def test_client_404_does_not_retry_and_post_never_retries() -> None:
    requests: list[httpx.Request] = []

    def not_found(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(404, request=request)

    settings = Settings(
        _env_file=None,
        retry_enabled=True,
        retry_initial_delay_seconds=0,
        retry_max_delay_seconds=0,
        circuit_breaker_enabled=False,
    )
    client, _, consul_http, service_http, _ = make_client(
        [registry_entry("student-a", 8101)], not_found, settings=settings
    )
    try:
        with pytest.raises(StudentServiceClientError) as get_error:
            await client.get_student(1)
        with pytest.raises(StudentServiceClientError) as post_error:
            await client.lookup_student(StudentLookupRequest(student_id=1))
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert get_error.value.status_code == 404
    assert post_error.value.status_code == 404
    assert len(requests) == 2


@pytest.mark.asyncio
async def test_typed_client_uses_only_last_known_good_data_for_get_fallback() -> None:
    failure = [False]

    def downstream(request: httpx.Request) -> httpx.Response:
        if failure[0]:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=student_response(), request=request)

    client, _, consul_http, service_http, _ = make_client(
        [registry_entry("student-a", 8101)],
        downstream,
        settings=Settings(
            _env_file=None,
            retry_enabled=False,
            circuit_breaker_enabled=False,
            fallback_cache_ttl_seconds=30,
        ),
    )
    try:
        normal = await client.get_student_with_fallback(1, request_id="first")
        failure[0] = True
        degraded = await client.get_student_with_fallback(
            1,
            request_id="second",
        )
        with pytest.raises(StudentServiceClientError) as missing:
            await client.get_student_with_fallback(2)
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert normal.degraded is False
    assert normal.source == "student_service"
    assert degraded.student.student_id == 1
    assert degraded.degraded is True
    assert degraded.fallback_used is True
    assert degraded.source == "last_known_good"
    assert degraded.reason == "student_service_unavailable"
    assert degraded.cache_age_seconds is not None
    assert missing.value.status_code == 503


@pytest.mark.asyncio
async def test_client_never_falls_back_over_application_404() -> None:
    mode = ["success"]

    def downstream(request: httpx.Request) -> httpx.Response:
        if mode[0] == "missing":
            return httpx.Response(404, request=request)
        if mode[0] == "unavailable":
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=student_response(), request=request)

    client, _, consul_http, service_http, _ = make_client(
        [registry_entry("student-a", 8101)],
        downstream,
        settings=Settings(
            _env_file=None,
            retry_enabled=False,
            circuit_breaker_enabled=False,
        ),
    )
    try:
        await client.get_student_with_fallback(1)
        mode[0] = "missing"
        with pytest.raises(StudentServiceClientError) as raised:
            await client.get_student_with_fallback(1)
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == 404


@pytest.mark.asyncio
async def test_retry_exhaustion_opens_breaker_once_per_logical_operation() -> None:
    requests: list[httpx.Request] = []

    def unavailable(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(503, request=request)

    client, _, consul_http, service_http, _ = make_client(
        [registry_entry("student-a", 8101)],
        unavailable,
        settings=Settings(
            _env_file=None,
            retry_enabled=True,
            retry_max_attempts=3,
            retry_initial_delay_seconds=0,
            retry_max_delay_seconds=0,
            circuit_breaker_enabled=True,
            circuit_breaker_sliding_window_size=2,
            circuit_breaker_minimum_calls=1,
        ),
    )
    try:
        with pytest.raises(StudentServiceClientError):
            await client.get_student(1)
        with pytest.raises(StudentServiceClientError) as rejected:
            await client.get_student(1)
        breaker_metrics = await client.circuit_breaker.snapshot()
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert len(requests) == 3
    assert rejected.value.status_code == 503
    assert breaker_metrics.state.value == "OPEN"
    assert breaker_metrics.failures == 1
    assert breaker_metrics.rejected_calls == 1


@pytest.mark.asyncio
async def test_post_transport_failure_is_not_retried() -> None:
    calls: list[int] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.port or 0)
        raise httpx.ConnectError("connection lost", request=request)

    client, _, consul_http, service_http, _ = make_client(
        [
            registry_entry("student-a", 8101),
            registry_entry("student-b", 8102),
        ],
        downstream,
        cache_ttl=30,
    )
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.lookup_student(StudentLookupRequest(student_id=1))
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == 503
    assert calls == [8101]


@pytest.mark.asyncio
async def test_post_server_error_is_not_retried() -> None:
    calls: list[int] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        calls.append(request.url.port or 0)
        return httpx.Response(500)

    client, _, consul_http, service_http, _ = make_client(
        [
            registry_entry("student-a", 8101),
            registry_entry("student-b", 8102),
        ],
        downstream,
    )
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.lookup_student(StudentLookupRequest(student_id=1))
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == 500
    assert calls == [8101]


@pytest.mark.asyncio
async def test_http_500_opens_breaker_without_retrying_get() -> None:
    settings = Settings(
        _env_file=None,
        retry_enabled=True,
        retry_max_attempts=3,
        retry_initial_delay_seconds=0,
        retry_max_delay_seconds=0,
        circuit_breaker_enabled=True,
        circuit_breaker_minimum_calls=1,
        circuit_breaker_sliding_window_size=1,
        circuit_breaker_failure_rate_threshold=50,
    )
    client, _, consul_http, service_http, requests = make_client(
        [registry_entry("student-a", 8101)],
        lambda request: httpx.Response(500, request=request),
        settings=settings,
    )
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.get_student(1)
        breaker = await client.circuit_breaker.snapshot()
        retry = await client.retry_policy.snapshot()
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == 500
    assert len(requests) == 1
    assert retry.attempts == 1
    assert breaker.state.value == "OPEN"
    assert breaker.failures == 1


@pytest.mark.asyncio
async def test_round_robin_and_discovery_cache_are_reused_by_client() -> None:
    client, consul, consul_http, service_http, requests = make_client(
        [
            registry_entry("student-b", 8102),
            registry_entry("student-a", 8101),
        ],
        lambda request: httpx.Response(
            200,
            json=student_response(
                student_id=1 if request.url.port == 8101 else 2,
                class_name="2A" if request.url.port == 8101 else "3B",
            ),
        ),
        cache_ttl=30,
    )
    try:
        first = await client.get_student(1)
        second = await client.get_student(2)
        metrics = consul.discovery_metrics()
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert [request.url.port for request in requests] == [8101, 8102]
    assert [first.class_name, second.class_name] == ["2A", "3B"]
    assert metrics["consul_discovery_requests"] == 1
    assert metrics["cache_hits"] == 1


@pytest.mark.asyncio
async def test_invalid_downstream_response_is_rejected() -> None:
    settings = Settings(
        _env_file=None,
        retry_enabled=True,
        retry_max_attempts=3,
        retry_initial_delay_seconds=0,
        retry_max_delay_seconds=0,
        circuit_breaker_enabled=False,
    )
    client, _, consul_http, service_http, requests = make_client(
        [registry_entry("student-a", 8101), registry_entry("student-b", 8102)],
        lambda request: httpx.Response(200, json={"student_id": "invalid"}),
        settings=settings,
    )
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.get_student(1)
        retry = await client.retry_policy.snapshot()
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == 502
    assert retry.attempts == 1
    assert len(requests) == 1


@pytest.mark.asyncio
async def test_no_healthy_instances_returns_service_unavailable() -> None:
    client, _, consul_http, service_http, requests = make_client(
        [registry_entry("student-critical", 8101, "critical")],
        lambda request: httpx.Response(200, json=student_response()),
    )
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.get_student(1)
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == 503
    assert requests == []


@pytest.mark.asyncio
async def test_consul_failure_returns_service_unavailable() -> None:
    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(500, request=request)
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=student_response())
        )
    )
    client = StudentServiceClient(consul, service_http, RoundRobinLoadBalancer())
    try:
        with pytest.raises(StudentServiceClientError) as raised:
            await client.get_student(1)
    finally:
        await service_http.aclose()
        await consul_http.aclose()

    assert raised.value.status_code == 503


def test_student_service_get_and_post_contracts() -> None:
    app = create_app(Settings(_env_file=None, service_name="student-service"))

    with TestClient(app) as client:
        get_response = client.get(
            "/api/students/1?class_name=2A",
            headers={"X-Request-ID": "student-trace"},
        )
        post_response = client.post(
            "/api/students/lookup",
            json={"student_id": 1, "class_name": "2A"},
        )
        missing = client.get("/api/students/99")
        class_mismatch = client.get("/api/students/1?class_name=3B")

    assert get_response.status_code == 200
    assert get_response.json() == student_response()
    assert get_response.headers["X-Request-ID"] == "student-trace"
    assert post_response.status_code == 200
    assert post_response.json() == student_response()
    assert missing.status_code == 404
    assert class_mismatch.status_code == 404


def test_grade_endpoints_use_typed_client_and_propagate_trace_id() -> None:
    registry = [registry_entry("student-a", 8101)]
    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=registry)
        )
    )
    consul = ConsulClient(
        "http://consul.test:8500",
        client=consul_http,
        discovery_cache_ttl_seconds=30,
    )
    downstream_requests: list[httpx.Request] = []

    def downstream(request: httpx.Request) -> httpx.Response:
        downstream_requests.append(request)
        return httpx.Response(200, json=student_response())

    service_http = httpx.AsyncClient(transport=httpx.MockTransport(downstream))
    app = create_app(
        Settings(_env_file=None, service_name="grade-service"),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            get_response = client.get(
                "/api/grades/student/1?class_name=2A",
                headers={"X-Request-ID": "grade-trace"},
            )
            post_response = client.post(
                "/api/grades/student/lookup",
                json={"student_id": 1, "class_name": "2A"},
            )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert get_response.status_code == 200
    assert get_response.json()["student"] == student_response()
    assert get_response.json()["request_id"] == "grade-trace"
    assert get_response.headers["X-Request-ID"] == "grade-trace"
    assert downstream_requests[0].method == "GET"
    assert downstream_requests[0].url.path == "/api/students/1"
    assert downstream_requests[0].url.params["class_name"] == "2A"
    assert downstream_requests[0].headers["X-Request-ID"] == "grade-trace"
    assert post_response.status_code == 200
    assert downstream_requests[1].method == "POST"
    assert downstream_requests[1].url.path == "/api/students/lookup"


def test_grade_endpoint_returns_identified_fallback_but_post_stays_unavailable() -> None:
    registry = [registry_entry("student-a", 8101)]
    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=registry, request=request)
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    availability = [True]

    def downstream(request: httpx.Request) -> httpx.Response:
        if not availability[0]:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=student_response(), request=request)

    service_http = httpx.AsyncClient(transport=httpx.MockTransport(downstream))
    app = create_app(
        Settings(
            _env_file=None,
            service_name="grade-service",
            retry_enabled=False,
            circuit_breaker_enabled=False,
        ),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app) as client:
            normal = client.get(
                "/api/grades/student/1",
                headers={"X-Request-ID": "normal-request"},
            )
            availability[0] = False
            degraded = client.get(
                "/api/grades/student/1",
                headers={"X-Request-ID": "degraded-request"},
            )
            post = client.post(
                "/api/grades/student/lookup",
                headers={"X-Request-ID": "post-request"},
                json={"student_id": 1, "class_name": "2A"},
            )
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert normal.status_code == 200
    assert "degraded" not in normal.json()
    assert degraded.status_code == 200
    assert degraded.json()["student"] == student_response()
    assert degraded.json()["degraded"] is True
    assert degraded.json()["fallback_used"] is True
    assert degraded.json()["source"] == "last_known_good"
    assert degraded.json()["reason"] == "student_service_unavailable"
    assert degraded.json()["cache_age_seconds"] >= 0
    assert degraded.json()["request_id"] == "degraded-request"
    assert degraded.headers["X-Request-ID"] == "degraded-request"
    assert post.status_code == 503


def test_grade_resilience_metrics_are_loopback_only_and_include_breaker_state() -> None:
    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=[registry_entry("student-a", 8101)],
                request=request,
            )
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=student_response(),
                request=request,
            )
        )
    )
    app = create_app(
        Settings(
            _env_file=None,
            service_name="grade-service",
            enable_dev_metrics=True,
            retry_enabled=False,
            circuit_breaker_enabled=True,
        ),
        consul_client=consul,
        service_http_client=service_http,
    )
    try:
        with TestClient(app, client=("127.0.0.1", 50000)) as client:
            response = client.get("/api/grades/student/1")
            metrics = client.get("/_internal/metrics/resilience")
        with TestClient(app, client=("203.0.113.8", 50000)) as client:
            hidden = client.get("/_internal/metrics/resilience")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 200
    assert metrics.status_code == 200
    snapshot = metrics.json()
    breaker = snapshot["circuit_breakers"]["grade-service:student-service"]
    assert breaker["state"] == "CLOSED"
    assert breaker["successes"] == 1
    assert snapshot["retry_policies"]["grade-service:student-service"][
        "operations"
    ] == 1
    assert hidden.status_code == 404


@pytest.mark.parametrize(
    ("downstream_status", "expected_status"),
    [(400, 400), (404, 404), (500, 500)],
)
def test_grade_endpoint_maps_downstream_errors_without_internal_details(
    downstream_status: int,
    expected_status: int,
) -> None:
    registry = [registry_entry("student-a", 8101)]
    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, json=registry)
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                downstream_status, text="private downstream detail"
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
            response = client.get("/api/grades/student/1")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == expected_status
    assert "private downstream detail" not in response.text


def test_httpx_connection_pool_is_shared_and_closed_with_app_lifespan() -> None:
    app = create_app(
        Settings(
            _env_file=None,
            service_name="grade-service",
            http_connect_timeout_seconds=1.25,
            http_read_timeout_seconds=3.5,
            http_pool_timeout_seconds=0.75,
        )
    )
    with TestClient(app):
        shared_client = app.state.service_http_client
        assert not shared_client.is_closed
        assert app.state.student_service_client._http_client is shared_client
        assert shared_client.timeout.connect == 1.25
        assert shared_client.timeout.read == 3.5
        assert shared_client.timeout.pool == 0.75

    assert shared_client.is_closed


def test_grade_endpoint_preserves_existing_direct_httpx_api() -> None:
    consul_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json=[registry_entry("student-a", 8101)],
            )
        )
    )
    consul = ConsulClient("http://consul.test:8500", client=consul_http)
    service_http = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(
                200,
                json={
                    "service_name": "student-service",
                    "instance_id": "student-a",
                    "listening_port": 8101,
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
            response = client.get("/api/grades/student-service")
    finally:
        asyncio.run(service_http.aclose())
        asyncio.run(consul_http.aclose())

    assert response.status_code == 200
    assert response.json()["selectedInstanceId"] == "student-a"
