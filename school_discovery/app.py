from __future__ import annotations

import ipaddress
import re
from contextlib import asynccontextmanager, nullcontext
from typing import Annotated, AsyncIterator
from uuid import uuid4

import httpx
from fastapi import FastAPI, HTTPException, Path, Query, Request, Response

from school_discovery.config import Settings
from school_discovery.consul import (
    ConsulClient,
    ConsulError,
    create_instance_id,
)
from school_discovery.load_balancer import RoundRobinLoadBalancer
from school_discovery.schemas import (
    GradeStudentResponse,
    StudentLookupRequest,
    StudentResponse,
)
from school_discovery.services import SAMPLE_STUDENTS, SERVICE_DEFINITIONS
from school_discovery.student_client import (
    StudentServiceClient,
    StudentServiceClientError,
)
from school_discovery.tracing import (
    TracingRuntime,
    bind_log_context,
    configure_tracing,
    reset_log_context,
)


def create_app(
    settings: Settings,
    consul_client: ConsulClient | None = None,
    service_http_client: httpx.AsyncClient | None = None,
    student_service_client: StudentServiceClient | None = None,
    tracing_runtime: TracingRuntime | None = None,
) -> FastAPI:
    try:
        definition = SERVICE_DEFINITIONS[settings.service_name]
    except KeyError as exc:
        supported = ", ".join(sorted(SERVICE_DEFINITIONS))
        raise ValueError(
            f"Unsupported service name {settings.service_name!r}; "
            f"expected one of: {supported}"
        ) from exc

    instance_id = create_instance_id(settings.service_name)
    tracing = tracing_runtime or configure_tracing(
        settings,
        settings.service_name,
        instance_id,
    )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = consul_client or ConsulClient(
            str(settings.consul_url),
            settings.consul_timeout_seconds,
            discovery_cache_ttl_seconds=settings.discovery_cache_ttl_seconds,
        )
        app.state.consul_client = client
        downstream_client = service_http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=settings.http_connect_timeout_seconds,
                read=settings.http_read_timeout_seconds,
                write=settings.http_read_timeout_seconds,
                pool=settings.http_pool_timeout_seconds,
            )
        )
        app.state.service_http_client = downstream_client
        app.state.tracing = tracing
        tracing.instrument_httpx_client(downstream_client)
        app.state.round_robin = RoundRobinLoadBalancer()
        app.state.student_service_client = student_service_client or (
            StudentServiceClient(
                client,
                downstream_client,
                app.state.round_robin,
                settings=settings,
                tracing_runtime=tracing,
            )
        )
        app.state.service_id = None
        try:
            yield
        finally:
            service_id = app.state.service_id
            try:
                if service_id is not None:
                    await client.deregister_service(service_id)
            finally:
                try:
                    tracing.shutdown()
                finally:
                    try:
                        if service_http_client is None:
                            await downstream_client.aclose()
                    finally:
                        if consul_client is None:
                            await client.close()

    app = FastAPI(title=settings.service_name, lifespan=lifespan)
    app.state.instance_id = instance_id
    app.state.listening_port = None
    app.state.tracing = tracing

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok"}

    @app.get("/info")
    async def info() -> dict[str, str | int]:
        listening_port = app.state.listening_port
        if listening_port is None:
            raise HTTPException(status_code=503, detail="HTTP listener is not ready")
        return {
            "service_name": settings.service_name,
            "instance_id": app.state.instance_id,
            "listening_port": listening_port,
        }

    if settings.enable_dev_metrics:

        @app.get("/_internal/metrics/discovery", include_in_schema=False)
        async def discovery_metrics(request: Request) -> dict[str, int | float]:
            return request.app.state.consul_client.discovery_metrics()

        if settings.service_name == "grade-service":

            @app.get("/_internal/metrics/resilience", include_in_schema=False)
            async def grade_resilience_metrics(request: Request) -> dict[str, object]:
                client_host = request.client.host if request.client else ""
                try:
                    loopback = ipaddress.ip_address(client_host).is_loopback
                except ValueError:
                    loopback = False
                if not loopback:
                    raise HTTPException(status_code=404, detail="Not found")
                return await request.app.state.student_service_client.resilience_snapshot()

    @app.get(definition.endpoint)
    async def example_data() -> dict[str, object]:
        return {
            "service_name": definition.name,
            "example": True,
            "items": list(definition.data),
        }

    if settings.service_name == "student-service":

        @app.get("/api/students/{student_id}", response_model=StudentResponse)
        async def get_student(
            request: Request,
            response: Response,
            student_id: Annotated[int, Path(gt=0)],
            class_name: Annotated[str | None, Query(min_length=1)] = None,
        ) -> StudentResponse:
            response.headers["X-Request-ID"] = _request_id(request)
            student = SAMPLE_STUDENTS.get(student_id)
            if student is None or (
                class_name is not None and student.class_name != class_name
            ):
                raise HTTPException(status_code=404, detail="Student not found")
            return student

        @app.post("/api/students/lookup", response_model=StudentResponse)
        async def lookup_student(
            lookup: StudentLookupRequest,
            request: Request,
            response: Response,
        ) -> StudentResponse:
            response.headers["X-Request-ID"] = _request_id(request)
            student = SAMPLE_STUDENTS.get(lookup.student_id)
            if student is None or (
                lookup.class_name is not None
                and student.class_name != lookup.class_name
            ):
                raise HTTPException(status_code=404, detail="Student not found")
            return student

    if settings.service_name == "grade-service":

        @app.get("/api/grades/student-service")
        async def student_service_info(request: Request) -> dict[str, str | int]:
            try:
                instances = (
                    await request.app.state.consul_client.discover_healthy_instances(
                        "student-service"
                    )
                )
            except ConsulError as exc:
                raise HTTPException(
                    status_code=503,
                    detail=f"Student service discovery failed: {exc}",
                ) from exc

            if not instances:
                raise HTTPException(
                    status_code=503,
                    detail="No healthy student-service instances are available",
                )

            failed_ids: set[str] = set()
            last_error: Exception | None = None
            for _ in range(len(instances)):
                selected = await request.app.state.round_robin.select(
                    instances, excluded_ids=failed_ids
                )
                if selected is None:
                    break
                host = (
                    f"[{selected.address}]"
                    if ":" in selected.address
                    else selected.address
                )
                try:
                    response = await request.app.state.service_http_client.get(
                        f"http://{host}:{selected.port}/info"
                    )
                    response.raise_for_status()
                    info = response.json()
                    responding_instance = _parse_student_info(info)
                    if (
                        responding_instance["service_name"] != "student-service"
                        or responding_instance["instance_id"] != selected.service_id
                        or responding_instance["listening_port"] != selected.port
                    ):
                        raise ValueError(
                            "Student service response does not match the discovered instance"
                        )
                    return {
                        "caller": "grade-service",
                        "target": "student-service",
                        "selectedInstanceId": responding_instance["instance_id"],
                        "selectedPort": responding_instance["listening_port"],
                        "healthyInstanceCount": len(instances),
                    }
                except (httpx.HTTPError, ValueError, TypeError) as exc:
                    if isinstance(exc, httpx.TransportError):
                        await request.app.state.consul_client.invalidate_discovery_cache(
                            "student-service"
                        )
                    failed_ids.add(selected.service_id)
                    last_error = exc

            raise HTTPException(
                status_code=503,
                detail=f"All discovered student-service instances failed: {last_error}",
            ) from last_error

        @app.get(
            "/api/grades/student/{student_id}",
            response_model=GradeStudentResponse,
            response_model_exclude_none=True,
        )
        async def grade_student(
            request: Request,
            response: Response,
            student_id: Annotated[int, Path(gt=0)],
            class_name: Annotated[str | None, Query(min_length=1)] = None,
        ) -> GradeStudentResponse:
            trace_id = _request_id(request)
            response.headers["X-Request-ID"] = trace_id
            try:
                result = await request.app.state.student_service_client.get_student_with_fallback(
                    student_id, class_name=class_name, request_id=trace_id
                )
            except StudentServiceClientError as exc:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=str(exc),
                ) from exc
            tracing_runtime: TracingRuntime = request.app.state.tracing
            span_scope = (
                tracing_runtime.tracer.start_as_current_span(
                    "school.grade.response.prepare",
                    attributes={
                        "operation.name": "grade.response.prepare",
                        "fallback.used": result.fallback_used,
                        "result.status": 200,
                    },
                )
                if tracing_runtime.enabled
                else nullcontext(None)
            )
            with span_scope:
                return GradeStudentResponse(
                    request_id=trace_id,
                    student=result.student,
                    degraded=result.degraded if result.degraded else None,
                    fallback_used=result.fallback_used if result.fallback_used else None,
                    source=result.source if result.degraded else None,
                    reason=result.reason,
                    cache_age_seconds=result.cache_age_seconds,
                )

        @app.post(
            "/api/grades/student/lookup",
            response_model=GradeStudentResponse,
        )
        async def grade_student_lookup(
            lookup: StudentLookupRequest,
            request: Request,
            response: Response,
        ) -> GradeStudentResponse:
            trace_id = _request_id(request)
            response.headers["X-Request-ID"] = trace_id
            try:
                student = (
                    await request.app.state.student_service_client.lookup_student(
                        lookup,
                        request_id=trace_id,
                    )
                )
            except StudentServiceClientError as exc:
                raise HTTPException(
                    status_code=exc.status_code,
                    detail=str(exc),
                ) from exc
            return GradeStudentResponse(request_id=trace_id, student=student)

    @app.middleware("http")
    async def correlation_middleware(
        request: Request,
        call_next: Callable[..., Any],
    ) -> Response:
        request_id = _request_id(request)
        request.state.request_id = request_id
        token = bind_log_context(request_id, settings.service_name)
        try:
            response = await call_next(request)
            response.headers["X-Request-ID"] = request_id
            return response
        finally:
            reset_log_context(token)

    tracing.instrument_fastapi(app)
    return app


def _request_id(request: Request) -> str:
    existing = getattr(request.state, "request_id", None)
    if isinstance(existing, str):
        return existing
    candidate = request.headers.get("X-Request-ID", "")
    if re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", candidate) is None:
        return str(uuid4())
    return candidate


def _parse_student_info(value: object) -> dict[str, str | int]:
    if not isinstance(value, dict):
        raise ValueError("Student service returned an invalid /info response")
    service_name = value.get("service_name")
    instance_id = value.get("instance_id")
    listening_port = value.get("listening_port")
    if (
        not isinstance(service_name, str)
        or not isinstance(instance_id, str)
        or not instance_id
        or isinstance(listening_port, bool)
        or not isinstance(listening_port, int)
        or not 1 <= listening_port <= 65535
    ):
        raise ValueError("Student service returned an invalid /info response")
    return {
        "service_name": service_name,
        "instance_id": instance_id,
        "listening_port": listening_port,
    }
