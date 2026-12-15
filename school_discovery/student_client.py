from __future__ import annotations

from urllib.parse import quote

import httpx
from pydantic import ValidationError

from school_discovery.consul import ConsulClient, ConsulError, ServiceInstance
from school_discovery.load_balancer import RoundRobinLoadBalancer
from school_discovery.schemas import StudentLookupRequest, StudentResponse


class StudentServiceClientError(RuntimeError):
    def __init__(self, message: str, status_code: int) -> None:
        super().__init__(message)
        self.status_code = status_code


class StudentServiceClient:
    """Typed HTTP client that discovers and load-balances student-service calls."""

    def __init__(
        self,
        consul_client: ConsulClient,
        http_client: httpx.AsyncClient,
        load_balancer: RoundRobinLoadBalancer,
    ) -> None:
        self._consul_client = consul_client
        self._http_client = http_client
        self._load_balancer = load_balancer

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
        return await self._request_student(
            "GET",
            f"/api/students/{student_id}",
            params=params,
            request_id=request_id,
            retry_safe=True,
            expected_student_id=student_id,
            expected_class_name=class_name,
        )

    async def lookup_student(
        self,
        lookup: StudentLookupRequest,
        *,
        request_id: str | None = None,
    ) -> StudentResponse:
        return await self._request_student(
            "POST",
            "/api/students/lookup",
            payload=lookup,
            request_id=request_id,
            retry_safe=False,
            expected_student_id=lookup.student_id,
            expected_class_name=lookup.class_name,
        )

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
        try:
            instances = await self._consul_client.discover_healthy_instances(
                "student-service"
            )
        except ConsulError as exc:
            raise StudentServiceClientError(
                "Student service discovery is unavailable", 503
            ) from exc

        if not instances:
            raise StudentServiceClientError(
                "No healthy student-service instances are available", 503
            )

        headers = {"X-Request-ID": request_id} if request_id else None
        failed_ids: set[str] = set()
        last_error: Exception | None = None
        attempts = len(instances) if retry_safe else 1

        for _ in range(attempts):
            instance = await self._load_balancer.select(
                instances, excluded_ids=failed_ids
            )
            if instance is None:
                break

            try:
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
                    continue
                break

            if 400 <= response.status_code < 500:
                raise StudentServiceClientError(
                    f"Student service returned HTTP {response.status_code}",
                    response.status_code,
                )

            if not 200 <= response.status_code < 300:
                last_error = StudentServiceClientError(
                    f"Student service returned HTTP {response.status_code}", 502
                )
                failed_ids.add(instance.service_id)
                if retry_safe:
                    continue
                break

            try:
                student = StudentResponse.model_validate(response.json())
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
                return student
            except (ValueError, TypeError, ValidationError) as exc:
                last_error = exc
                failed_ids.add(instance.service_id)
                if retry_safe:
                    continue
                break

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
