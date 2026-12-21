from __future__ import annotations

import contextvars
import logging
import re
import threading
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

import httpx
from opentelemetry import trace
from opentelemetry.context import Context
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
from opentelemetry.propagate import set_global_textmap
from opentelemetry.propagators.composite import CompositePropagator
from opentelemetry.sdk.resources import Resource
from opentelemetry.sdk.trace import Tracer, TracerProvider
from opentelemetry.sdk.trace.export import (
    BatchSpanProcessor,
    SimpleSpanProcessor,
    SpanExporter,
)
from opentelemetry.sdk.trace.sampling import ParentBased, TraceIdRatioBased
from opentelemetry.trace import Span, Status, StatusCode
from opentelemetry.trace.propagation.tracecontext import (
    TraceContextTextMapPropagator,
)
from starlette.types import ASGIApp

from school_discovery.config import Settings

logger = logging.getLogger(__name__)

_REQUEST_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "school_request_id", default=None
)
_SERVICE_NAME: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "school_service_name", default=None
)
_PROPAGATOR_LOCK = threading.Lock()
_PROPAGATOR_CONFIGURED = False
_STUDENT_ID_PATH = re.compile(r"(/(?:api/)?students?/)\d+(?=/|$)")


@dataclass(frozen=True)
class LogContextToken:
    request_id: contextvars.Token[str | None]
    service_name: contextvars.Token[str | None]


def bind_log_context(request_id: str, service_name: str) -> LogContextToken:
    return LogContextToken(
        request_id=_REQUEST_ID.set(request_id),
        service_name=_SERVICE_NAME.set(service_name),
    )


def reset_log_context(token: LogContextToken) -> None:
    _REQUEST_ID.reset(token.request_id)
    _SERVICE_NAME.reset(token.service_name)


class TraceContextLogFilter(logging.Filter):
    def filter(self, record: logging.LogRecord) -> bool:
        span_context = trace.get_current_span().get_span_context()
        record.trace_id = (
            f"{span_context.trace_id:032x}" if span_context.is_valid else None
        )
        record.span_id = (
            f"{span_context.span_id:016x}" if span_context.is_valid else None
        )
        record.request_id = _REQUEST_ID.get()
        if not hasattr(record, "service_name") or record.service_name is None:
            record.service_name = _SERVICE_NAME.get()
        return True


def sanitize_http_path(path: str) -> str:
    return _STUDENT_ID_PATH.sub(r"\1{student_id}", path)


def _configure_w3c_propagation() -> None:
    global _PROPAGATOR_CONFIGURED
    with _PROPAGATOR_LOCK:
        if not _PROPAGATOR_CONFIGURED:
            set_global_textmap(
                CompositePropagator([TraceContextTextMapPropagator()])
            )
            _PROPAGATOR_CONFIGURED = True


def _server_request_hook(span: Span, scope: dict[str, Any]) -> None:
    raw_path = scope.get("path")
    if isinstance(raw_path, str) and span.is_recording():
        path = sanitize_http_path(raw_path)
        server = scope.get("server")
        host = str(server[0]) if isinstance(server, (tuple, list)) else "unknown"
        scheme = str(scope.get("scheme", "http"))
        span.set_attributes(
            {
                "url.full": f"{scheme}://{host}{path}",
                "http.url": f"{scheme}://{host}{path}",
                "url.path": path,
                "url.query": "",
                "http.target": path,
            }
        )
    route = scope.get("route")
    route_path = getattr(route, "path", None)
    if route_path and span.is_recording():
        span.set_attribute("http.route", route_path)


async def _httpx_request_hook(span: Span, request: Any) -> None:
    if not span.is_recording():
        return
    path = sanitize_http_path(request.url.path)
    safe_host = (
        f"[{request.url.host}]"
        if ":" in request.url.host
        else request.url.host
    )
    safe_url = f"{request.url.scheme}://{safe_host}{path}"
    if request.url.port is not None:
        safe_url = f"{request.url.scheme}://{safe_host}:{request.url.port}{path}"
    span.set_attribute("url.full", safe_url)
    span.set_attribute("http.url", safe_url)
    span.set_attribute("url.path", path)
    span.set_attribute("url.query", "")


class TracingRuntime:
    def __init__(
        self,
        *,
        service_name: str,
        provider: TracerProvider | None,
    ) -> None:
        self.service_name = service_name
        self.provider = provider
        self._instrumented_clients: list[
            tuple[HTTPXClientInstrumentor, httpx.AsyncClient]
        ] = []
        self._shutdown = False

    @property
    def enabled(self) -> bool:
        return self.provider is not None

    @property
    def tracer(self) -> Tracer:
        if self.provider is None:
            return trace.get_tracer("school_discovery")
        return self.provider.get_tracer("school_discovery")

    def instrument_fastapi(self, app: Any) -> None:
        if self.provider is not None:
            FastAPIInstrumentor.instrument_app(
                app,
                tracer_provider=self.provider,
                server_request_hook=_server_request_hook,
                http_capture_headers_server_request=[],
                http_capture_headers_server_response=[],
                http_capture_headers_sanitize_fields=[
                    "authorization",
                    "proxy-authorization",
                    "cookie",
                    "set-cookie",
                ],
            )

    def instrument_httpx_client(self, client: httpx.AsyncClient) -> None:
        if self.provider is None:
            return
        instrumentor = HTTPXClientInstrumentor()
        instrumentor.instrument_client(
            client,
            tracer_provider=self.provider,
            request_hook=_httpx_request_hook,
        )
        self._instrumented_clients.append((instrumentor, client))

    def add_event(
        self,
        name: str,
        attributes: Mapping[str, str | int | float | bool] | None = None,
    ) -> None:
        span = trace.get_current_span()
        if not span.is_recording():
            return
        try:
            span.add_event(name, attributes=attributes)
        except Exception:
            logger.warning("Unable to record tracing event %s", name, exc_info=True)

    def record_error(
        self,
        span: Span,
        *,
        error_type: str,
        status_code: int | None = None,
        description: str = "Operation failed",
    ) -> None:
        if not span.is_recording():
            return
        attributes: dict[str, str | int | bool] = {
            "error.type": error_type,
            "error": True,
        }
        if status_code is not None:
            attributes["result.status"] = status_code
        span.set_attributes(attributes)
        span.set_status(Status(StatusCode.ERROR, description))
        span.add_event("exception", {"exception.type": error_type})

    def shutdown(self) -> None:
        if self.provider is None or self._shutdown:
            return
        self._shutdown = True
        for instrumentor, client in reversed(self._instrumented_clients):
            try:
                instrumentor.uninstrument_client(client)
            except Exception:
                logger.warning(
                    "Unable to remove HTTPX tracing instrumentation",
                    exc_info=True,
                )
        try:
            if not self.provider.force_flush(timeout_millis=2000):
                logger.warning("OpenTelemetry span flush timed out")
        except Exception:
            logger.warning("OpenTelemetry span flush failed", exc_info=True)
        try:
            self.provider.shutdown()
        except Exception:
            logger.warning("OpenTelemetry provider shutdown failed", exc_info=True)


def configure_tracing(
    settings: Settings,
    service_name: str,
    instance_id: str,
    *,
    span_exporter: SpanExporter | None = None,
) -> TracingRuntime:
    if not settings.otel_tracing_enabled:
        return TracingRuntime(service_name=service_name, provider=None)

    _configure_w3c_propagation()
    resolved_service_name = settings.otel_service_name or service_name
    resource = Resource.create(
        {
            "service.name": resolved_service_name,
            "service.instance.id": instance_id,
        }
    )
    provider = TracerProvider(
        resource=resource,
        sampler=ParentBased(
            TraceIdRatioBased(settings.otel_traces_sampler_probability)
        ),
        shutdown_on_exit=False,
    )
    if span_exporter is None:
        endpoint = str(settings.otel_exporter_otlp_endpoint).rstrip("/")
        if not endpoint.endswith("/v1/traces"):
            endpoint = f"{endpoint}/v1/traces"
        span_exporter = OTLPSpanExporter(endpoint=endpoint)
        processor = BatchSpanProcessor(span_exporter)
    else:
        processor = SimpleSpanProcessor(span_exporter)
    provider.add_span_processor(processor)
    return TracingRuntime(
        service_name=resolved_service_name,
        provider=provider,
    )


def extract_trace_context(carrier: Mapping[str, str]) -> Context:
    _configure_w3c_propagation()
    from opentelemetry.propagate import extract

    return extract(carrier)
