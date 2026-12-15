from __future__ import annotations

import argparse
import asyncio
import ipaddress
import json
import logging
import math
import re
import time
from collections import deque
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx
import uvicorn
from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from school_discovery.config import Settings, get_settings
from school_discovery.consul import ConsulClient, ConsulError, ServiceInstance
from school_discovery.load_balancer import RoundRobinLoadBalancer

logger = logging.getLogger("school_discovery.gateway")

HOP_BY_HOP_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailer",
    "transfer-encoding",
    "upgrade",
}
SAFE_RETRY_METHODS = {"GET", "HEAD", "OPTIONS"}


@dataclass(frozen=True)
class GatewayRoute:
    service_name: str
    prefix: str
    backend_root: str
    preserve_api_prefix: bool = False


GATEWAY_ROUTES = (
    GatewayRoute("student-service", "/api/students", "/students", True),
    GatewayRoute("grade-service", "/api/grades", "/grades", True),
    GatewayRoute("schedule-service", "/api/schedule", "/lessons"),
    GatewayRoute("attendance-service", "/api/attendance", "/attendance"),
    GatewayRoute("fee-service", "/api/fees", "/fees"),
)


@dataclass(frozen=True)
class RateLimitDecision:
    allowed: bool
    remaining: int
    retry_after_seconds: int | None = None


class ProcessLocalRateLimiter:
    """Concurrency-safe sliding-window limiter scoped to one Gateway process."""

    def __init__(
        self,
        limit: int = 30,
        window_seconds: float = 60.0,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if limit <= 0:
            raise ValueError("limit must be positive")
        if not math.isfinite(window_seconds) or window_seconds <= 0:
            raise ValueError("window_seconds must be finite and positive")
        self._limit = limit
        self._window_seconds = window_seconds
        self._monotonic = monotonic
        self._events: dict[str, deque[float]] = {}
        self._lock = asyncio.Lock()
        self._checks = 0

    async def check(self, client_key: str) -> RateLimitDecision:
        async with self._lock:
            now = self._monotonic()
            self._checks += 1
            cutoff = now - self._window_seconds
            if self._checks % 256 == 0:
                for key, queued_events in tuple(self._events.items()):
                    while queued_events and queued_events[0] <= cutoff:
                        queued_events.popleft()
                    if not queued_events:
                        self._events.pop(key, None)

            events = self._events.setdefault(client_key, deque())
            while events and events[0] <= cutoff:
                events.popleft()
            if len(events) >= self._limit:
                retry_after = max(
                    1,
                    math.ceil(self._window_seconds - (now - events[0])),
                )
                return RateLimitDecision(False, 0, retry_after)

            if not events:
                self._events.pop(client_key, None)
                events = deque()
                self._events[client_key] = events
            events.append(now)
            remaining = self._limit - len(events)
            return RateLimitDecision(True, remaining)


class GatewayMetrics:
    """Bounded, process-local request and upstream observability."""

    def __init__(self, latency_sample_limit: int = 5000) -> None:
        self._lock = asyncio.Lock()
        self._request_count = 0
        self._status_counts: dict[int, int] = {}
        self._total_duration_ms = 0.0
        self._latencies: deque[float] = deque(maxlen=latency_sample_limit)
        self._load_balancer_selections: dict[str, dict[str, int]] = {}
        self._downstream_failures = 0
        self._failover_attempts = 0
        self._pool_timeouts = 0

    async def record_request(self, status_code: int, duration_ms: float) -> None:
        async with self._lock:
            self._request_count += 1
            self._status_counts[status_code] = (
                self._status_counts.get(status_code, 0) + 1
            )
            self._total_duration_ms += duration_ms
            self._latencies.append(duration_ms)

    async def record_selection(self, service_name: str, instance_id: str) -> None:
        async with self._lock:
            service_selections = self._load_balancer_selections.setdefault(
                service_name, {}
            )
            service_selections[instance_id] = (
                service_selections.get(instance_id, 0) + 1
            )

    async def record_downstream_failure(self) -> None:
        async with self._lock:
            self._downstream_failures += 1

    async def record_failover_attempt(self) -> None:
        async with self._lock:
            self._failover_attempts += 1

    async def record_pool_timeout(self) -> None:
        async with self._lock:
            self._pool_timeouts += 1

    async def snapshot(
        self,
        *,
        consul_metrics: dict[str, int | float],
        rate_limit_requests: int,
        rate_limit_window_seconds: float,
    ) -> dict[str, Any]:
        async with self._lock:
            latencies = sorted(self._latencies)
            p95_index = max(0, math.ceil(len(latencies) * 0.95) - 1)
            return {
                "process_local": True,
                "request_count": self._request_count,
                "http_status_distribution": {
                    str(status): count
                    for status, count in sorted(self._status_counts.items())
                },
                "average_request_duration_ms": (
                    round(self._total_duration_ms / self._request_count, 3)
                    if self._request_count
                    else 0.0
                ),
                "p95_request_duration_ms": (
                    round(latencies[p95_index], 3) if latencies else 0.0
                ),
                "latency_sample_count": len(latencies),
                "latency_sample_limit": self._latencies.maxlen,
                "consul_discovery": consul_metrics,
                "load_balancer_selections": {
                    service_name: dict(sorted(selections.items()))
                    for service_name, selections in sorted(
                        self._load_balancer_selections.items()
                    )
                },
                "downstream_failures": self._downstream_failures,
                "failover_attempts": self._failover_attempts,
                "pool_timeouts": self._pool_timeouts,
                "rate_limit": {
                    "requests": rate_limit_requests,
                    "window_seconds": rate_limit_window_seconds,
                },
            }


class GatewayUpstreamError(RuntimeError):
    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


def create_gateway_app(
    settings: Settings | None = None,
    *,
    consul_client: ConsulClient | None = None,
    service_http_client: httpx.AsyncClient | None = None,
    rate_limiter: ProcessLocalRateLimiter | None = None,
) -> FastAPI:
    resolved_settings = settings or get_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        discovery = consul_client or ConsulClient(
            str(resolved_settings.consul_url),
            resolved_settings.consul_timeout_seconds,
            discovery_cache_ttl_seconds=(
                resolved_settings.discovery_cache_ttl_seconds
            ),
        )
        upstream_http = service_http_client or httpx.AsyncClient(
            timeout=httpx.Timeout(
                connect=resolved_settings.http_connect_timeout_seconds,
                read=resolved_settings.http_read_timeout_seconds,
                write=resolved_settings.http_read_timeout_seconds,
                pool=resolved_settings.http_pool_timeout_seconds,
            )
        )
        app.state.consul_client = discovery
        app.state.service_http_client = upstream_http
        app.state.load_balancers = {
            route.service_name: RoundRobinLoadBalancer()
            for route in GATEWAY_ROUTES
        }
        app.state.gateway_metrics = GatewayMetrics()
        app.state.rate_limiter = rate_limiter or ProcessLocalRateLimiter(
            resolved_settings.gateway_rate_limit_requests,
            resolved_settings.gateway_rate_limit_window_seconds,
        )
        try:
            yield
        finally:
            try:
                if service_http_client is None:
                    await upstream_http.aclose()
            finally:
                if consul_client is None:
                    await discovery.close()

    app = FastAPI(title="api-gateway", lifespan=lifespan)
    app.state.instance_id = f"api-gateway-{uuid4()}"
    app.state.listening_port: int | None = None

    @app.middleware("http")
    async def request_middleware(request: Request, call_next: Callable[..., Any]) -> Response:
        started = time.perf_counter()
        request_id = _request_id(request.headers.get("X-Request-ID", ""))
        request.state.request_id = request_id
        client_key = request.client.host if request.client else "unknown"
        decision: RateLimitDecision | None = None
        if request.url.path not in {
            "/health",
            "/ready",
            "/info",
            "/_internal/metrics",
        }:
            decision = await request.app.state.rate_limiter.check(client_key)
            if not decision.allowed:
                response = JSONResponse(
                    status_code=429,
                    content={"detail": "Rate limit exceeded"},
                    headers={"Retry-After": str(decision.retry_after_seconds)},
                )
            else:
                response = await call_next(request)
        else:
            response = await call_next(request)

        elapsed_ms = (time.perf_counter() - started) * 1000
        await request.app.state.gateway_metrics.record_request(
            response.status_code, elapsed_ms
        )
        response.headers["X-Request-ID"] = request_id
        response.headers["X-Gateway-Duration-Ms"] = f"{elapsed_ms:.2f}"
        if decision is not None:
            response.headers["X-RateLimit-Limit"] = str(
                resolved_settings.gateway_rate_limit_requests
            )
            response.headers["X-RateLimit-Remaining"] = str(decision.remaining)
            if decision.retry_after_seconds is not None:
                response.headers["Retry-After"] = str(
                    decision.retry_after_seconds
                )
        logger.info(
            "Gateway request completed",
            extra={
                "event": "gateway_request",
                "request_id": request_id,
                "client_ip": client_key,
                "method": request.method,
                "path": request.url.path,
                "status_code": response.status_code,
                "duration_ms": round(elapsed_ms, 2),
            },
        )
        return response

    @app.exception_handler(GatewayUpstreamError)
    async def upstream_error_handler(
        request: Request,
        exc: GatewayUpstreamError,
    ) -> JSONResponse:
        return JSONResponse(
            status_code=exc.status_code,
            content={"detail": exc.detail},
        )

    @app.exception_handler(Exception)
    async def internal_error_handler(
        request: Request,
        exc: Exception,
    ) -> JSONResponse:
        logger.exception(
            "Gateway internal error",
            extra={
                "event": "gateway_internal_error",
                "request_id": getattr(request.state, "request_id", "unknown"),
            },
        )
        return JSONResponse(
            status_code=500,
            content={"detail": "Internal gateway error"},
        )

    @app.get("/health")
    async def health() -> dict[str, str]:
        return {"status": "ok", "service": "api-gateway"}

    @app.get("/ready")
    async def ready(request: Request) -> JSONResponse:
        try:
            await request.app.state.consul_client.discover_healthy_instances(
                "student-service"
            )
        except ConsulError:
            return JSONResponse(
                status_code=503,
                content={"status": "not_ready", "consul": "unavailable"},
            )
        return JSONResponse(
            status_code=200,
            content={"status": "ready", "consul": "available"},
        )

    @app.get("/info")
    async def info() -> Response:
        port = app.state.listening_port
        if port is None:
            return JSONResponse(
                status_code=503,
                content={"detail": "HTTP listener is not ready"},
            )
        return JSONResponse(
            content={
                "service_name": "api-gateway",
                "instance_id": app.state.instance_id,
                "listening_port": port,
            }
        )

    @app.get("/_internal/metrics")
    async def metrics(request: Request) -> JSONResponse:
        client_host = request.client.host if request.client else ""
        try:
            is_loopback = ipaddress.ip_address(client_host).is_loopback
        except ValueError:
            is_loopback = False
        if not is_loopback:
            return JSONResponse(
                status_code=404,
                content={"detail": "Not found"},
            )
        snapshot = await request.app.state.gateway_metrics.snapshot(
            consul_metrics=request.app.state.consul_client.discovery_metrics(),
            rate_limit_requests=(
                resolved_settings.gateway_rate_limit_requests
            ),
            rate_limit_window_seconds=(
                resolved_settings.gateway_rate_limit_window_seconds
            ),
        )
        return JSONResponse(content=snapshot)

    for route in GATEWAY_ROUTES:
        _register_routes(app, route)

    return app


def _register_routes(app: FastAPI, route: GatewayRoute) -> None:
    methods = ["GET", "HEAD", "OPTIONS", "POST", "PUT", "PATCH", "DELETE"]

    async def root_proxy(request: Request) -> Response:
        return await _proxy(request, route, "")

    async def path_proxy(request: Request, path: str) -> Response:
        return await _proxy(request, route, path)

    app.add_api_route(
        route.prefix,
        root_proxy,
        methods=methods,
        name=f"proxy_{route.service_name.replace('-', '_')}_root",
    )
    app.add_api_route(
        f"{route.prefix}/{{path:path}}",
        path_proxy,
        methods=methods,
        name=f"proxy_{route.service_name.replace('-', '_')}_path",
    )


async def _proxy(
    request: Request,
    route: GatewayRoute,
    path: str,
) -> Response:
    consul: ConsulClient = request.app.state.consul_client
    try:
        instances = await consul.discover_healthy_instances(route.service_name)
    except ConsulError as exc:
        raise GatewayUpstreamError(
            503, "Service discovery is temporarily unavailable"
        ) from exc
    if not instances:
        raise GatewayUpstreamError(
            503, f"No healthy {route.service_name} instances are available"
        )

    safe_retry = request.method in SAFE_RETRY_METHODS
    attempts = len(instances) if safe_retry else 1
    failed_ids: set[str] = set()
    last_error: Exception | None = None
    for attempt_index in range(attempts):
        instance: ServiceInstance | None = await request.app.state.load_balancers[
            route.service_name
        ].select(instances, excluded_ids=failed_ids)
        if instance is None:
            break
        metrics: GatewayMetrics = request.app.state.gateway_metrics
        await metrics.record_selection(route.service_name, instance.service_id)
        try:
            upstream = await request.app.state.service_http_client.request(
                request.method,
                _instance_url(instance, _upstream_path(route, path)),
                params=list(request.query_params.multi_items()),
                content=await request.body(),
                headers=_forward_request_headers(request),
            )
        except httpx.PoolTimeout as exc:
            await metrics.record_pool_timeout()
            raise GatewayUpstreamError(
                503, "Gateway connection pool is unavailable"
            ) from exc
        except httpx.TransportError as exc:
            await metrics.record_downstream_failure()
            await consul.invalidate_discovery_cache(route.service_name)
            failed_ids.add(instance.service_id)
            last_error = exc
            if safe_retry:
                if attempt_index + 1 < attempts:
                    await metrics.record_failover_attempt()
                continue
            break

        if upstream.status_code >= 500:
            await metrics.record_downstream_failure()
        if upstream.status_code in {204, 304} or request.method == "HEAD":
            return Response(
                content=upstream.content,
                status_code=upstream.status_code,
                headers=_forward_response_headers(upstream, request),
            )
        try:
            payload = upstream.json()
        except (ValueError, json.JSONDecodeError) as exc:
            await metrics.record_downstream_failure()
            raise GatewayUpstreamError(
                502, "Upstream service returned an invalid response"
            ) from exc
        return JSONResponse(
            content=payload,
            status_code=upstream.status_code,
            headers=_forward_response_headers(upstream, request),
        )

    if isinstance(last_error, httpx.PoolTimeout):
        raise GatewayUpstreamError(
            503, "Gateway connection pool is unavailable"
        ) from last_error
    if isinstance(last_error, httpx.TimeoutException):
        raise GatewayUpstreamError(504, "Upstream service timed out") from last_error
    if last_error is not None:
        raise GatewayUpstreamError(
            503, f"{route.service_name} instances are unavailable"
        ) from last_error
    raise GatewayUpstreamError(
        503, f"No healthy {route.service_name} instances are available"
    )


def _upstream_path(route: GatewayRoute, path: str) -> str:
    if route.preserve_api_prefix:
        if not path:
            return route.backend_root
        return f"{route.prefix}/{quote(path, safe='/%')}"
    if not path:
        return route.backend_root
    return f"/{quote(path, safe='/%')}"


def _instance_url(instance: ServiceInstance, path: str) -> str:
    address = f"[{instance.address}]" if ":" in instance.address else instance.address
    return f"http://{address}:{instance.port}{path}"


def _forward_request_headers(request: Request) -> dict[str, str]:
    excluded = set(HOP_BY_HOP_HEADERS)
    excluded.update(
        token.strip().lower()
        for token in request.headers.get("connection", "").split(",")
        if token.strip()
    )
    excluded.update(
        {
            "host",
            "content-length",
            "x-forwarded-for",
            "x-forwarded-host",
            "x-forwarded-proto",
            "x-request-id",
        }
    )
    headers = {
        name: value
        for name, value in request.headers.items()
        if name.lower() not in excluded
        and not name.lower().startswith("x-forwarded-")
    }
    headers["X-Request-ID"] = request.state.request_id
    return headers


def _forward_response_headers(
    upstream: httpx.Response,
    request: Request,
) -> dict[str, str]:
    excluded = set(HOP_BY_HOP_HEADERS)
    excluded.update(
        token.strip().lower()
        for token in upstream.headers.get("connection", "").split(",")
        if token.strip()
    )
    excluded.update({"content-length", "content-encoding", "x-request-id"})
    headers = {
        name: value
        for name, value in upstream.headers.items()
        if name.lower() not in excluded
    }
    headers["X-Request-ID"] = request.state.request_id
    return headers


def _request_id(candidate: str) -> str:
    if re.fullmatch(r"[A-Za-z0-9._:-]{1,128}", candidate):
        return candidate
    return str(uuid4())


class GatewayJsonLogFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            "message": record.getMessage(),
        }
        for field in (
            "event",
            "request_id",
            "client_ip",
            "method",
            "path",
            "status_code",
            "duration_ms",
        ):
            value = getattr(record, field, None)
            if value is not None:
                payload[field] = value
        if record.exc_info:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def configure_logging() -> None:
    handler = logging.StreamHandler()
    handler.setFormatter(GatewayJsonLogFormatter())
    logger.handlers.clear()
    logger.addHandler(handler)
    logger.setLevel(logging.INFO)
    logger.propagate = False


def main() -> None:
    parser = argparse.ArgumentParser(description="Run the school API Gateway")
    parser.add_argument("--service-name", default="api-gateway")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8080)
    parser.add_argument("--process-token", help=argparse.SUPPRESS)
    args = parser.parse_args()
    if args.service_name != "api-gateway":
        parser.error("--service-name must be api-gateway")

    configure_logging()
    app = create_gateway_app(get_settings())
    app.state.listening_port = args.port
    uvicorn.run(
        app,
        host=args.host,
        port=args.port,
        log_level="info",
        log_config=None,
    )


if __name__ == "__main__":
    main()
