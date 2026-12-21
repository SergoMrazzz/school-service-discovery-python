from __future__ import annotations

import asyncio
import logging
from collections.abc import Sequence
from contextlib import AsyncExitStack

import httpx
import pytest
from fastapi import FastAPI, Response
from httpx import ASGITransport
from opentelemetry import propagate, trace
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)
from opentelemetry.sdk.trace import ReadableSpan
from opentelemetry.sdk.trace.export import SpanExportResult, SpanExporter

from school_discovery.config import Settings
from school_discovery.circuit_breaker import (
    AsyncCircuitBreaker,
    CircuitBreakerOpenError,
)
from school_discovery.app import create_app
from school_discovery.retry import RetryPolicy
from school_discovery.schemas import StudentResponse
from school_discovery.student_client import StudentServiceClient
from school_discovery.gateway import create_gateway_app
from school_discovery.tracing import (
    TraceContextLogFilter,
    bind_log_context,
    configure_tracing,
    extract_trace_context,
    reset_log_context,
    sanitize_http_path,
)
from school_discovery.consul import ConsulClient
from school_discovery.load_balancer import RoundRobinLoadBalancer


def enabled_settings(**overrides: object) -> Settings:
    return Settings(
        _env_file=None,
        service_name="grade-service",
        otel_tracing_enabled=True,
        **overrides,
    )


def test_disabled_tracing_creates_no_provider() -> None:
    runtime = configure_tracing(
        Settings(_env_file=None, service_name="student-service"),
        "student-service",
        "student-service-test",
    )

    assert not runtime.enabled
    runtime.add_event("ignored")
    runtime.shutdown()


def test_exporter_failures_do_not_escape_application_spans() -> None:
    class BrokenExporter(SpanExporter):
        def export(self, spans: Sequence[ReadableSpan]) -> SpanExportResult:
            raise RuntimeError("simulated exporter failure")

        def shutdown(self) -> None:
            raise RuntimeError("simulated exporter shutdown failure")

    runtime = configure_tracing(
        enabled_settings(),
        "grade-service",
        "grade-service-instance-a",
        span_exporter=BrokenExporter(),
    )
    with runtime.tracer.start_as_current_span("request"):
        pass
    runtime.shutdown()
    runtime.shutdown()


def test_resource_uses_logical_service_and_instance_names() -> None:
    exporter = InMemorySpanExporter()
    runtime = configure_tracing(
        enabled_settings(),
        "grade-service",
        "grade-service-instance-a",
        span_exporter=exporter,
    )
    try:
        with runtime.tracer.start_as_current_span("test.operation"):
            pass
        span = exporter.get_finished_spans()[0]
    finally:
        runtime.shutdown()

    assert span.resource.attributes["service.name"] == "grade-service"
    assert span.resource.attributes["service.instance.id"] == "grade-service-instance-a"


def test_configured_sampling_probability_is_applied() -> None:
    runtime = configure_tracing(
        enabled_settings(otel_traces_sampler_probability=0),
        "grade-service",
        "grade-service-instance-a",
        span_exporter=InMemorySpanExporter(),
    )
    try:
        decision = runtime.provider.sampler.should_sample(
            parent_context=None,
            trace_id=1,
            name="sampling.test",
            kind=None,
            attributes=None,
            links=None,
        )
    finally:
        runtime.shutdown()

    assert decision.decision.name == "DROP"


def test_w3c_traceparent_and_tracestate_propagate() -> None:
    runtime = configure_tracing(
        enabled_settings(),
        "grade-service",
        "grade-service-instance-a",
        span_exporter=InMemorySpanExporter(),
    )
    carrier: dict[str, str] = {}
    try:
        with runtime.tracer.start_as_current_span("parent"):
            propagate.inject(carrier)
        assert carrier["traceparent"].startswith("00-")
        extracted = extract_trace_context(carrier)
        child_context = trace.get_current_span(extracted).get_span_context()
        assert child_context.is_valid

        carrier["tracestate"] = "vendor=value"
        extracted_with_state = extract_trace_context(carrier)
        state = trace.get_current_span(extracted_with_state).get_span_context()
        assert state.trace_flags.sampled
        assert state.trace_state.get("vendor") == "value"
    finally:
        runtime.shutdown()


def test_invalid_and_missing_traceparent_do_not_create_valid_parent() -> None:
    runtime = configure_tracing(
        enabled_settings(),
        "grade-service",
        "grade-service-instance-a",
        span_exporter=InMemorySpanExporter(),
    )
    try:
        for carrier in ({}, {"traceparent": "invalid"}):
            context = extract_trace_context(carrier)
            assert not trace.get_current_span(context).get_span_context().is_valid
    finally:
        runtime.shutdown()


def test_fastapi_and_httpx_instrumentation_preserve_parent_child_trace() -> None:
    async def verify() -> tuple[list[object], httpx.Response]:
        exporter = InMemorySpanExporter()
        runtime = configure_tracing(
            enabled_settings(),
            "grade-service",
            "grade-service-instance-a",
            span_exporter=exporter,
        )
        app = FastAPI()
        runtime.instrument_fastapi(app)

        @app.get("/api/students/{student_id}")
        async def student(student_id: int) -> dict[str, int]:
            return {"student_id": student_id}

        client = httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        )
        runtime.instrument_httpx_client(client)
        try:
            response = await client.get(
                "/api/students/17?class_name=private"
            )
            spans = exporter.get_finished_spans()
        finally:
            runtime.shutdown()
            await client.aclose()
        return spans, response

    spans, response = asyncio.run(verify())
    assert response.status_code == 200
    assert {span.name for span in spans} >= {
        "GET",
        "GET /api/students/{student_id}",
    }
    assert len({span.context.trace_id for span in spans}) == 1
    client_span = next(span for span in spans if span.kind.name == "CLIENT")
    server_span = next(
        span
        for span in spans
        if span.name == "GET /api/students/{student_id}"
    )
    assert server_span.parent.span_id == client_span.context.span_id
    assert client_span.context.span_id != server_span.context.span_id
    for span in spans:
        for attribute in ("http.url", "url.full", "url.path", "http.target", "url.query"):
            value = span.attributes.get(attribute)
            if value is not None:
                assert "17" not in str(value)
                assert "private" not in str(value)


def test_http_404_is_not_recorded_as_infrastructure_error() -> None:
    async def verify() -> list[object]:
        exporter = InMemorySpanExporter()
        runtime = configure_tracing(
            enabled_settings(),
            "grade-service",
            "grade-service-instance-a",
            span_exporter=exporter,
        )
        app = FastAPI()
        runtime.instrument_fastapi(app)

        @app.get("/status/{code}")
        async def status(code: int) -> Response:
            return Response(status_code=code)

        client = httpx.AsyncClient(
            transport=ASGITransport(app=app),
            base_url="http://testserver",
        )
        try:
            for code in (404, 500, 503):
                response = await client.get(f"/status/{code}")
                assert response.status_code == code
            return exporter.get_finished_spans()
        finally:
            runtime.shutdown()
            await client.aclose()

    spans = asyncio.run(verify())
    request_spans = [
        span
        for span in spans
        if span.name == "GET /status/{code}"
    ]
    assert len(request_spans) == 3
    status_by_code = {
        response_code: span.status.status_code
        for response_code, span in zip((404, 500, 503), request_spans)
    }
    assert status_by_code[404].name == "UNSET"
    assert status_by_code[500].name == "ERROR"
    assert status_by_code[503].name == "ERROR"


def test_retry_attempts_are_spans_under_one_logical_parent() -> None:
    async def verify() -> list[object]:
        exporter = InMemorySpanExporter()
        runtime = configure_tracing(
            enabled_settings(),
            "grade-service",
            "grade-service-instance-a",
            span_exporter=exporter,
        )
        policy = RetryPolicy(
            max_attempts=2,
            initial_delay_seconds=0,
            max_delay_seconds=0,
            tracer=runtime.tracer,
            event_callback=runtime.add_event,
        )
        calls = 0
        try:
            with runtime.tracer.start_as_current_span("logical.operation"):

                async def fail_once() -> str:
                    nonlocal calls
                    calls += 1
                    if calls == 1:
                        raise httpx.ConnectError("unavailable")
                    return "ok"

                assert await policy.execute(fail_once, should_retry=lambda _: True) == "ok"
            return exporter.get_finished_spans()
        finally:
            runtime.shutdown()

    spans = asyncio.run(verify())
    attempts = [span for span in spans if span.name == "school.retry.attempt"]
    assert len(attempts) == 2
    assert [span.attributes["retry.attempt"] for span in attempts] == [1, 2]
    assert len({span.context.trace_id for span in spans}) == 1
    assert all(span.parent.span_id != 0 for span in attempts)
    parent = next(span for span in spans if span.name == "logical.operation")
    assert any(event.name == "retry.scheduled" for event in parent.events)


def test_non_retryable_http_404_is_not_marked_as_infrastructure_failure() -> None:
    async def verify() -> list[object]:
        exporter = InMemorySpanExporter()
        runtime = configure_tracing(
            enabled_settings(),
            "grade-service",
            "grade-service-instance-a",
            span_exporter=exporter,
        )
        policy = RetryPolicy(
            max_attempts=3,
            tracer=runtime.tracer,
        )

        class NotFoundError(RuntimeError):
            status_code = 404

        async def not_found() -> None:
            raise NotFoundError("Student not found")

        try:
            with runtime.tracer.start_as_current_span("not_found.operation"):
                with pytest.raises(NotFoundError):
                    await policy.execute(
                        not_found,
                        should_retry=lambda _: False,
                    )
            return exporter.get_finished_spans()
        finally:
            runtime.shutdown()

    spans = asyncio.run(verify())
    attempt = next(span for span in spans if span.name == "school.retry.attempt")
    assert attempt.status.status_code.name == "UNSET"
    assert attempt.attributes["result.status"] == 404
    assert "error.type" not in attempt.attributes


def test_log_context_isolated_between_concurrent_requests() -> None:
    async def verify() -> list[tuple[str | None, str | None, str | None]]:
        exporter = InMemorySpanExporter()
        runtime = configure_tracing(
            enabled_settings(),
            "grade-service",
            "grade-service-instance-a",
            span_exporter=exporter,
        )
        log_filter = TraceContextLogFilter()
        barrier = asyncio.Event()
        ready = 0

        async def worker(request_id: str) -> tuple[str | None, str | None, str | None]:
            nonlocal ready
            token = bind_log_context(request_id, "grade-service")
            try:
                with runtime.tracer.start_as_current_span(f"request.{request_id}"):
                    ready += 1
                    if ready == 2:
                        barrier.set()
                    await barrier.wait()
                    record = logging.LogRecord(
                        "test", logging.INFO, "", 1, "message", (), None
                    )
                    log_filter.filter(record)
                    return record.request_id, record.trace_id, record.service_name
            finally:
                reset_log_context(token)

        try:
            return await asyncio.gather(worker("request-a"), worker("request-b"))
        finally:
            runtime.shutdown()

    values = asyncio.run(verify())
    assert {value[0] for value in values} == {"request-a", "request-b"}
    assert len({value[1] for value in values}) == 2
    assert {value[2] for value in values} == {"grade-service"}


def test_student_ids_are_redacted_from_http_paths() -> None:
    assert sanitize_http_path("/api/students/19848") == "/api/students/{student_id}"
    assert (
        sanitize_http_path("/api/grades/student/19848")
        == "/api/grades/student/{student_id}"
    )
    assert sanitize_http_path("/api/students/lookup") == "/api/students/lookup"


def test_circuit_breaker_state_events_include_rejection_and_recovery() -> None:
    async def verify() -> list[object]:
        exporter = InMemorySpanExporter()
        runtime = configure_tracing(
            enabled_settings(),
            "grade-service",
            "grade-service-instance-a",
            span_exporter=exporter,
        )
        now = [0.0]
        breaker = AsyncCircuitBreaker(
            "grade-service:student-service",
            failure_rate_threshold=100,
            sliding_window_size=2,
            minimum_calls=1,
            open_duration_seconds=5,
            half_open_max_calls=1,
            monotonic=lambda: now[0],
            event_callback=runtime.add_event,
        )
        try:
            with runtime.tracer.start_as_current_span("grade.request"):

                async def fail() -> None:
                    raise RuntimeError("downstream failure")

                with pytest.raises(RuntimeError):
                    await breaker.call(fail)
                with pytest.raises(CircuitBreakerOpenError):
                    await breaker.call(fail)
                now[0] += 5
                await breaker.call(lambda: asyncio.sleep(0, result="recovered"))
            return exporter.get_finished_spans()
        finally:
            runtime.shutdown()

    spans = asyncio.run(verify())
    parent = next(span for span in spans if span.name == "grade.request")
    state_changes = [
        event
        for event in parent.events
        if event.name == "circuit_breaker.state_change"
    ]
    assert [
        (event.attributes["circuit_breaker.from"], event.attributes["circuit_breaker.to"])
        for event in state_changes
    ] == [("CLOSED", "OPEN"), ("OPEN", "HALF_OPEN"), ("HALF_OPEN", "CLOSED")]
    assert any(event.name == "circuit_breaker.rejected" for event in parent.events)


def test_fallback_event_is_recorded_without_student_attributes() -> None:
    async def verify() -> tuple[list[object], StudentResponse]:
        exporter = InMemorySpanExporter()
        runtime = configure_tracing(
            enabled_settings(retry_enabled=False, circuit_breaker_enabled=False),
            "grade-service",
            "grade-service-instance-a",
            span_exporter=exporter,
        )
        attempts = 0

        def consul_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json=[
                    {
                        "Service": {
                            "ID": "student-instance-a",
                            "Service": "student-service",
                            "Address": "127.0.0.1",
                            "Port": 8101,
                        },
                        "Checks": [{"Status": "passing"}],
                    }
                ],
                request=request,
            )

        def student_handler(request: httpx.Request) -> httpx.Response:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                return httpx.Response(
                    200,
                    json={
                        "student_id": 1,
                        "first_name": "Test",
                        "last_name": "Student",
                        "class_name": "2A",
                        "example": True,
                    },
                    request=request,
                )
            return httpx.Response(503, request=request)

        consul_http = httpx.AsyncClient(
            transport=httpx.MockTransport(consul_handler)
        )
        student_http = httpx.AsyncClient(
            transport=httpx.MockTransport(student_handler)
        )
        consul = ConsulClient(
            "http://consul.test:8500",
            client=consul_http,
            discovery_cache_ttl_seconds=0,
        )
        runtime.instrument_httpx_client(student_http)
        client = StudentServiceClient(
            consul,
            student_http,
            RoundRobinLoadBalancer(),
            settings=enabled_settings(
                retry_enabled=False,
                circuit_breaker_enabled=False,
            ),
            tracing_runtime=runtime,
        )
        try:
            with runtime.tracer.start_as_current_span("fallback.test"):
                await client.get_student_with_fallback(1)
                result = await client.get_student_with_fallback(1)
            return exporter.get_finished_spans(), result.student
        finally:
            runtime.shutdown()
            await student_http.aclose()
            await consul_http.aclose()

    spans, student = asyncio.run(verify())
    assert student.student_id == 1
    fallback_span = next(
        span
        for span in spans
        if span.name == "school.student.lookup_with_fallback"
        and span.attributes.get("fallback.used") is True
    )
    assert fallback_span.attributes["fallback.source"] == "last_known_good"
    assert any(event.name == "fallback.activated" for event in fallback_span.events)
    assert "student_id" not in fallback_span.attributes
    failed_lookup = next(
        span
        for span in spans
        if span.name == "school.student.lookup"
        and span.attributes.get("result.status") == 503
    )
    assert failed_lookup.status.status_code.name == "ERROR"


def test_full_gateway_grade_student_path_shares_one_trace() -> None:
    async def verify() -> tuple[list[object], httpx.Response]:
        export_by_service = {
            name: InMemorySpanExporter()
            for name in ("api-gateway", "grade-service", "student-service")
        }
        runtimes = {
            name: configure_tracing(
                Settings(
                    _env_file=None,
                    service_name=name,
                    otel_tracing_enabled=True,
                    retry_enabled=False,
                    circuit_breaker_enabled=False,
                ),
                name,
                f"{name}-instance",
                span_exporter=export_by_service[name],
            )
            for name in export_by_service
        }

        def registry(service_name: str, service_id: str, port: int) -> list[dict]:
            return [
                {
                    "Service": {
                        "ID": service_id,
                        "Service": service_name,
                        "Address": "127.0.0.1",
                        "Port": port,
                    },
                    "Checks": [{"Status": "passing"}],
                }
            ]

        def consul_client(service_name: str, service_id: str, port: int) -> ConsulClient:
            async def handle(request: httpx.Request) -> httpx.Response:
                return httpx.Response(
                    200,
                    json=registry(service_name, service_id, port),
                    request=request,
                )

            client = httpx.AsyncClient(transport=httpx.MockTransport(handle))
            consul_clients.append(client)
            return ConsulClient(
                "http://consul.test:8500",
                client=client,
                discovery_cache_ttl_seconds=0,
            )

        consul_clients: list[httpx.AsyncClient] = []
        student_app = create_app(
            Settings(_env_file=None, service_name="student-service"),
            tracing_runtime=runtimes["student-service"],
        )
        grade_consul = consul_client(
            "student-service",
            "student-instance",
            8101,
        )
        grade_http = httpx.AsyncClient(
            transport=ASGITransport(app=student_app),
            base_url="http://student.test",
        )
        grade_app = create_app(
            Settings(
                _env_file=None,
                service_name="grade-service",
                retry_enabled=False,
                circuit_breaker_enabled=False,
            ),
            consul_client=grade_consul,
            service_http_client=grade_http,
            tracing_runtime=runtimes["grade-service"],
        )
        gateway_consul = consul_client("grade-service", "grade-instance", 8201)
        gateway_http = httpx.AsyncClient(
            transport=ASGITransport(app=grade_app),
            base_url="http://grade.test",
        )
        gateway_app = create_gateway_app(
            Settings(
                _env_file=None,
                service_name="api-gateway",
                retry_enabled=False,
                circuit_breaker_enabled=False,
            ),
            consul_client=gateway_consul,
            service_http_client=gateway_http,
            tracing_runtime=runtimes["api-gateway"],
        )

        try:
            async with AsyncExitStack() as stack:
                for app in (student_app, grade_app, gateway_app):
                    await stack.enter_async_context(app.router.lifespan_context(app))
                async with httpx.AsyncClient(
                    transport=ASGITransport(app=gateway_app),
                    base_url="http://gateway.test",
                ) as external_client:
                    response = await external_client.get(
                        "/api/grades/student/1",
                        headers={
                            "traceparent": (
                                "00-4bf92f3577b34da6a3ce929d0e0e4736-"
                                "00f067aa0ba902b7-01"
                            ),
                            "tracestate": "vendor=value",
                            "X-Request-ID": "end-to-end-42",
                        },
                    )
            spans = [
                span
                for exporter in export_by_service.values()
                for span in exporter.get_finished_spans()
            ]
            return spans, response
        finally:
            await gateway_http.aclose()
            await grade_http.aclose()
            for client in consul_clients:
                await client.aclose()

    spans, response = asyncio.run(verify())
    assert response.status_code == 200
    assert response.headers["X-Request-ID"] == "end-to-end-42"
    assert response.json()["request_id"] == "end-to-end-42"
    assert {span.resource.attributes["service.name"] for span in spans} == {
        "api-gateway",
        "grade-service",
        "student-service",
    }
    assert {span.context.trace_id for span in spans} == {
        int("4bf92f3577b34da6a3ce929d0e0e4736", 16)
    }
    assert len({span.context.span_id for span in spans}) == len(spans)
    span_names = {span.name for span in spans}
    assert {
        "school.gateway.request",
        "school.discovery.resolve",
        "school.loadbalancer.select",
        "school.student.lookup",
        "school.student.validate",
        "school.grade.response.prepare",
    }.issubset(span_names)
    gateway_client = next(
        span
        for span in spans
        if span.resource.attributes["service.name"] == "api-gateway"
        and span.kind.name == "CLIENT"
    )
    grade_server = next(
        span
        for span in spans
        if span.resource.attributes["service.name"] == "grade-service"
        and span.attributes.get("http.route")
        == "/api/grades/student/{student_id}"
    )
    grade_client = next(
        span
        for span in spans
        if span.resource.attributes["service.name"] == "grade-service"
        and span.kind.name == "CLIENT"
    )
    student_server = next(
        span
        for span in spans
        if span.resource.attributes["service.name"] == "student-service"
        and span.attributes.get("http.route")
        == "/api/students/{student_id}"
    )
    assert grade_server.parent.span_id == gateway_client.context.span_id
    assert student_server.parent.span_id == grade_client.context.span_id
