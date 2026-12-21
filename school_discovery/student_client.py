from __future__ import annotations

import asyncio
import time
from collections.abc import Awaitable, Callable
from contextlib import nullcontext
from dataclasses import asdict, dataclass
from urllib.parse import quote

import httpx
from pydantic import ValidationError

from school_discovery.circuit_breaker import (
    AsyncCircuitBreaker,
    CircuitBreakerOpenError,
)
from school_discovery.config import Settings
from school_discovery.consul import ConsulClient, ConsulError, ServiceInstance
from school_discovery.fallback import LastKnownGoodCache
from school_discovery.load_balancer import RoundRobinLoadBalancer
from school_discovery.retry import RetryOperationTimeout, RetryPolicy
from school_discovery.resilience_metrics import ResilienceMetrics
from school_discovery.schemas import StudentLookupRequest, StudentResponse
from school_discovery.tracing import TracingRuntime


class StudentServiceClientError(RuntimeError):
    def __init__(
        self,
        message: str,
        status_code: int,
        *,
        retryable: bool | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.retryable = (
            status_code in {502, 503, 504} if retryable is None else retryable
        )


@dataclass(frozen=True)
class StudentLookupResult:
    student: StudentResponse
    degraded: bool = False
    fallback_used: bool = False
    source: str = "student_service"
    reason: str | None = None
    cache_age_seconds: float | None = None


class StudentServiceClient:
    """Typed HTTP client that discovers and load-balances student-service calls."""

    def __init__(
        self,
        consul_client: ConsulClient,
        http_client: httpx.AsyncClient,
        load_balancer: RoundRobinLoadBalancer,
        *,
        settings: Settings | None = None,
        circuit_breaker: AsyncCircuitBreaker[StudentResponse] | None = None,
        retry_policy: RetryPolicy | None = None,
        resilience_metrics: ResilienceMetrics | None = None,
        tracing_runtime: TracingRuntime | None = None,
    ) -> None:
        resolved_settings = settings or Settings(_env_file=None)
        self._consul_client = consul_client
        self._http_client = http_client
        self._load_balancer = load_balancer
        self._tracing = (
            tracing_runtime if tracing_runtime and tracing_runtime.enabled else None
        )
        self._tracer = self._tracing.tracer if self._tracing else None
        self.resilience_metrics = resilience_metrics or ResilienceMetrics()
        self._dependency = "grade-service:student-service"
        self.fallback_cache: LastKnownGoodCache[StudentResponse] = LastKnownGoodCache(
            ttl_seconds=resolved_settings.fallback_cache_ttl_seconds,
            max_entries=resolved_settings.fallback_cache_max_entries,
            copy_value=lambda value: value.model_copy(deep=True),
        )
        self.retry_policy = retry_policy or RetryPolicy(
            max_attempts=resolved_settings.retry_max_attempts,
            initial_delay_seconds=resolved_settings.retry_initial_delay_seconds,
            backoff_multiplier=resolved_settings.retry_backoff_multiplier,
            max_delay_seconds=resolved_settings.retry_max_delay_seconds,
            operation_timeout_seconds=(
                resolved_settings.resilience_operation_timeout_seconds
            ),
            enabled=resolved_settings.retry_enabled,
            tracer=self._tracer,
            event_callback=self._tracing.add_event if self._tracing else None,
        )
        self.circuit_breaker = circuit_breaker or AsyncCircuitBreaker(
            self._dependency,
            failure_rate_threshold=(
                resolved_settings.circuit_breaker_failure_rate_threshold
            ),
            sliding_window_size=(
                resolved_settings.circuit_breaker_sliding_window_size
            ),
            minimum_calls=resolved_settings.circuit_breaker_minimum_calls,
            open_duration_seconds=(
                resolved_settings.circuit_breaker_open_duration_seconds
            ),
            half_open_max_calls=(
                resolved_settings.circuit_breaker_half_open_max_calls
            ),
            enabled=resolved_settings.circuit_breaker_enabled,
            failure_predicate=self._is_infrastructure_failure,
            event_callback=self._tracing.add_event if self._tracing else None,
        )

    async def get_student_with_fallback(
        self,
        student_id: int,
        *,
        class_name: str | None = None,
        request_id: str | None = None,
    ) -> StudentLookupResult:
        cache_key = self._cache_key(student_id, class_name)
        span_scope = (
            self._tracer.start_as_current_span(
                "school.student.lookup_with_fallback",
                attributes={
                    "operation.name": "student.lookup_with_fallback",
                    "fallback.used": False,
                },
                record_exception=False,
                set_status_on_exception=False,
            )
            if self._tracer
            else nullcontext(None)
        )
        with span_scope as span:
            try:
                student = await self.get_student(
                    student_id,
                    class_name=class_name,
                    request_id=request_id,
                )
            except StudentServiceClientError as exc:
                if exc.status_code not in {502, 503, 504}:
                    raise
                cached = await self.fallback_cache.get(cache_key)
                if cached is None:
                    if self._tracing:
                        self._tracing.add_event(
                            "fallback.unavailable",
                            {
                                "fallback.used": False,
                                "fallback.reason": self._fallback_reason(
                                    exc.status_code
                                ),
                            },
                        )
                        if span is not None and exc.status_code >= 500:
                            self._tracing.record_error(
                                span,
                                error_type=type(exc).__name__,
                                status_code=exc.status_code,
                                description="No fallback response is available",
                            )
                    raise
                result = StudentLookupResult(
                    student=cached.value,
                    degraded=True,
                    fallback_used=True,
                    source="last_known_good",
                    reason=self._fallback_reason(exc.status_code),
                    cache_age_seconds=round(cached.age_seconds, 3),
                )
                if span is not None and span.is_recording():
                    span.set_attribute("fallback.used", True)
                    span.set_attribute("fallback.source", "last_known_good")
                    span.set_attribute("fallback.reason", result.reason or "unknown")
                if self._tracing:
                    self._tracing.add_event(
                        "fallback.activated",
                        {
                            "fallback.used": True,
                            "fallback.source": "last_known_good",
                            "fallback.reason": result.reason or "unknown",
                        },
                    )
                await self.resilience_metrics.record_fallback(
                    self._dependency, result.reason or "unknown"
                )
                return result
            if span is not None and span.is_recording():
                span.set_attribute("result.status", 200)
            return StudentLookupResult(student=student)

    async def get_student(
        self,
        student_id: int,
        *,
        class_name: str | None = None,
        request_id: str | None = None,
    ) -> StudentResponse:
        if student_id <= 0:
            raise ValueError("student_id must be positive")
        params = {"class_name": class_name} if class_name is not None else None
        return await self._run_resilient_call(
            lambda: self._request_student(
                "GET",
                f"/api/students/{student_id}",
                params=params,
                request_id=request_id,
                retry_safe=True,
                expected_student_id=student_id,
                expected_class_name=class_name,
            ),
            retry_safe=True,
        )

    async def lookup_student(
        self,
        lookup: StudentLookupRequest,
        *,
        request_id: str | None = None,
    ) -> StudentResponse:
        return await self._run_resilient_call(
            lambda: self._request_student(
                "POST",
                "/api/students/lookup",
                payload=lookup,
                request_id=request_id,
                retry_safe=False,
                expected_student_id=lookup.student_id,
                expected_class_name=lookup.class_name,
            ),
            retry_safe=False,
        )

    async def _run_resilient_call(
        self,
        operation: Callable[[], Awaitable[StudentResponse]],
        *,
        retry_safe: bool,
    ) -> StudentResponse:
        span_scope = (
            self._tracer.start_as_current_span(
                "school.student.lookup",
                attributes={
                    "operation.name": "student.lookup",
                    "fallback.used": False,
                },
                record_exception=False,
                set_status_on_exception=False,
            )
            if self._tracer
            else nullcontext(None)
        )
        with span_scope as span:
            try:
                result = await self._run_resilient_call_inner(
                    operation,
                    retry_safe=retry_safe,
                )
            except StudentServiceClientError as exc:
                if span is not None and span.is_recording() and exc.status_code >= 500:
                    self._tracing.record_error(
                        span,
                        error_type=type(exc).__name__,
                        status_code=exc.status_code,
                        description="Student service operation failed",
                    )
                raise
            if span is not None and span.is_recording():
                span.set_attribute("result.status", 200)
            return result

    async def _run_resilient_call_inner(
        self,
        operation: Callable[[], Awaitable[StudentResponse]],
        *,
        retry_safe: bool,
    ) -> StudentResponse:
        started = time.perf_counter()

        async def protected_operation() -> StudentResponse:
            try:
                return await self.retry_policy.execute(
                    operation,
                    should_retry=self._is_retryable_failure,
                    retry_safe=retry_safe,
                )
            except RetryOperationTimeout as exc:
                raise StudentServiceClientError(
                    "Student service operation exceeded its time budget", 504
                ) from exc

        try:
            try:
                result = await self.circuit_breaker.call(protected_operation)
            except CircuitBreakerOpenError as exc:
                raise StudentServiceClientError(
                    "Student service is temporarily unavailable", 503
                ) from exc
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            succeeded = not (
                isinstance(exc, StudentServiceClientError)
                and exc.status_code >= 500
            )
            await self.resilience_metrics.record_operation(
                self._dependency,
                succeeded=succeeded,
                duration_ms=(time.perf_counter() - started) * 1000,
            )
            raise
        await self.resilience_metrics.record_operation(
            self._dependency,
            succeeded=True,
            duration_ms=(time.perf_counter() - started) * 1000,
        )
        return result

    async def resilience_snapshot(self) -> dict[str, object]:
        breaker = await self.circuit_breaker.snapshot()
        retry = await self.retry_policy.snapshot()
        return {
            "calls": await self.resilience_metrics.snapshot(),
            "circuit_breakers": {breaker.dependency: asdict(breaker)},
            "retry_policies": {breaker.dependency: asdict(retry)},
            "fallback_cache": await self.fallback_cache.snapshot(),
        }

    @staticmethod
    def _is_infrastructure_failure(exc: Exception) -> bool:
        if isinstance(exc, StudentServiceClientError):
            return exc.status_code >= 500
        return True

    @staticmethod
    def _is_retryable_failure(exc: Exception) -> bool:
        return isinstance(exc, StudentServiceClientError) and exc.retryable

    @staticmethod
    def _cache_key(student_id: int, class_name: str | None) -> tuple[int, str | None]:
        return student_id, class_name

    @staticmethod
    def _fallback_reason(status_code: int) -> str:
        if status_code == 504:
            return "student_service_timeout"
        if status_code == 502:
            return "student_service_invalid_or_failed_response"
        return "student_service_unavailable"

    async def _request_student(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, str] | None = None,
        payload: StudentLookupRequest | None = None,
        request_id: str | None,
        retry_safe: bool,
        expected_student_id: int,
        expected_class_name: str | None,
    ) -> StudentResponse:
        discovery_scope = (
            self._tracer.start_as_current_span(
                "school.discovery.resolve",
                attributes={
                    "discovery.service.name": "student-service",
                },
                record_exception=False,
                set_status_on_exception=False,
            )
            if self._tracer
            else nullcontext(None)
        )
        with discovery_scope as discovery_span:
            try:
                instances = await self._consul_client.discover_healthy_instances(
                    "student-service"
                )
            except ConsulError as exc:
                if discovery_span is not None:
                    self._tracing.record_error(
                        discovery_span,
                        error_type=type(exc).__name__,
                        status_code=503,
                        description="Service discovery failed",
                    )
                raise StudentServiceClientError(
                    "Student service discovery is unavailable", 503
                ) from exc
            if discovery_span is not None and discovery_span.is_recording():
                discovery_span.set_attribute("result.status", 200 if instances else 503)

        if not instances:
            raise StudentServiceClientError(
                "No healthy student-service instances are available", 503
            )

        headers = {"X-Request-ID": request_id} if request_id else None
        failed_ids: set[str] = set()
        last_error: Exception | None = None
        attempts = len(instances) if retry_safe else 1

        for attempt_index in range(attempts):
            selection_scope = (
                self._tracer.start_as_current_span(
                    "school.loadbalancer.select",
                    attributes={
                        "discovery.service.name": "student-service",
                    },
                    record_exception=False,
                    set_status_on_exception=False,
                )
                if self._tracer
                else nullcontext(None)
            )
            with selection_scope as selection_span:
                instance = await self._load_balancer.select(
                    instances, excluded_ids=failed_ids
                )
                if instance is not None and selection_span is not None:
                    selection_span.set_attribute(
                        "selected.instance", instance.service_id
                    )
            if instance is None:
                break

            try:
                await self.resilience_metrics.increment(
                    self._dependency, "downstream_attempts"
                )
                response = await self._http_client.request(
                    method,
                    self._instance_url(instance, path),
                    params=params,
                    json=payload.model_dump(mode="json") if payload else None,
                    headers=headers,
                )
            except httpx.PoolTimeout as exc:
                raise StudentServiceClientError(
                    "Student service connection pool is unavailable", 503
                ) from exc
            except httpx.TransportError as exc:
                await self._consul_client.invalidate_discovery_cache(
                    "student-service"
                )
                failed_ids.add(instance.service_id)
                last_error = exc
                if retry_safe:
                    if attempt_index + 1 < attempts:
                        await self.resilience_metrics.increment(
                            self._dependency, "instance_failover_attempts"
                        )
                    continue
                break

            if 400 <= response.status_code < 500:
                raise StudentServiceClientError(
                    f"Student service returned HTTP {response.status_code}",
                    response.status_code,
                )

            if not 200 <= response.status_code < 300:
                last_error = StudentServiceClientError(
                    f"Student service returned HTTP {response.status_code}",
                    response.status_code,
                )
                failed_ids.add(instance.service_id)
                if retry_safe:
                    continue
                break

            try:
                validation_scope = (
                    self._tracer.start_as_current_span(
                        "school.student.validate",
                        attributes={
                            "operation.name": "student.validate",
                        },
                        record_exception=False,
                        set_status_on_exception=False,
                    )
                    if self._tracer
                    else nullcontext(None)
                )
                with validation_scope as validation_span:
                    student = StudentResponse.model_validate(response.json())
                    if validation_span is not None:
                        validation_span.set_attribute("result.status", 200)
                if (
                    student.student_id != expected_student_id
                    or (
                        expected_class_name is not None
                        and student.class_name != expected_class_name
                    )
                ):
                    raise ValueError(
                        "Student service response does not match the request"
                    )
                await self.fallback_cache.put(
                    self._cache_key(expected_student_id, expected_class_name),
                    student,
                )
                return student
            except (ValueError, TypeError, ValidationError) as exc:
                raise StudentServiceClientError(
                    "Student service returned an invalid response",
                    502,
                    retryable=False,
                ) from exc

        if isinstance(last_error, (httpx.ReadTimeout, httpx.WriteTimeout)):
            raise StudentServiceClientError(
                "Student service timed out while processing the request", 504
            ) from last_error
        if isinstance(last_error, StudentServiceClientError):
            raise last_error
        if last_error is not None and not isinstance(
            last_error, (httpx.ConnectError, httpx.ConnectTimeout)
        ):
            raise StudentServiceClientError(
                "Student service returned an invalid response", 502
            ) from last_error
        raise StudentServiceClientError(
            "All healthy student-service instances are unavailable", 503
        ) from last_error

    @staticmethod
    def _instance_url(instance: ServiceInstance, path: str) -> str:
        host = f"[{instance.address}]" if ":" in instance.address else instance.address
        return f"http://{host}:{instance.port}{quote(path, safe='/%')}"
