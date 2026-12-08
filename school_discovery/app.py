from __future__ import annotations

from contextlib import asynccontextmanager
from typing import AsyncIterator

import httpx
from fastapi import FastAPI, HTTPException, Request

from school_discovery.config import Settings
from school_discovery.consul import (
    ConsulClient,
    ConsulError,
    create_instance_id,
)
from school_discovery.load_balancer import RoundRobinLoadBalancer
from school_discovery.services import SERVICE_DEFINITIONS


def create_app(
    settings: Settings,
    consul_client: ConsulClient | None = None,
    service_http_client: httpx.AsyncClient | None = None,
) -> FastAPI:
    try:
        definition = SERVICE_DEFINITIONS[settings.service_name]
    except KeyError as exc:
        supported = ", ".join(sorted(SERVICE_DEFINITIONS))
        raise ValueError(
            f"Unsupported service name {settings.service_name!r}; "
            f"expected one of: {supported}"
        ) from exc

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        client = consul_client or ConsulClient(
            str(settings.consul_url),
            settings.consul_timeout_seconds,
        )
        app.state.consul_client = client
        downstream_client = service_http_client or httpx.AsyncClient(
            timeout=settings.consul_timeout_seconds
        )
        app.state.service_http_client = downstream_client
        app.state.round_robin = RoundRobinLoadBalancer()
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
                    if service_http_client is None:
                        await downstream_client.aclose()
                finally:
                    if consul_client is None:
                        await client.close()

    app = FastAPI(title=settings.service_name, lifespan=lifespan)
    app.state.instance_id = create_instance_id(settings.service_name)
    app.state.listening_port = None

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

    @app.get(definition.endpoint)
    async def example_data() -> dict[str, object]:
        return {
            "service_name": definition.name,
            "example": True,
            "items": list(definition.data),
        }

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
                    failed_ids.add(selected.service_id)
                    last_error = exc

            raise HTTPException(
                status_code=503,
                detail=f"All discovered student-service instances failed: {last_error}",
            ) from last_error

    return app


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
