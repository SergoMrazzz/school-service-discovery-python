from __future__ import annotations

import asyncio
import math
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import quote
from uuid import uuid4

import httpx


class ConsulError(RuntimeError):
    """Raised when a Consul operation fails or returns an invalid response."""


@dataclass(frozen=True)
class ServiceInstance:
    service_id: str
    service_name: str
    address: str
    port: int


def create_instance_id(service_name: str) -> str:
    return f"{service_name}-{uuid4()}"


class ConsulClient:
    def __init__(
        self,
        consul_url: str,
        timeout_seconds: float = 5.0,
        client: httpx.AsyncClient | None = None,
        discovery_cache_ttl_seconds: float = 0.0,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        if (
            not math.isfinite(discovery_cache_ttl_seconds)
            or discovery_cache_ttl_seconds < 0
        ):
            raise ValueError(
                "discovery_cache_ttl_seconds must be finite and not negative"
            )
        self._base_url = consul_url.rstrip("/")
        self._client = client or httpx.AsyncClient(timeout=timeout_seconds)
        self._owns_client = client is None
        self._discovery_cache_ttl_seconds = discovery_cache_ttl_seconds
        self._monotonic = monotonic
        self._discovery_cache: dict[
            str, tuple[float, tuple[ServiceInstance, ...]]
        ] = {}
        self._discovery_locks: dict[str, asyncio.Lock] = {}
        self._discovery_locks_guard = asyncio.Lock()
        self._discovery_metrics = {
            "cache_hits": 0,
            "cache_misses": 0,
            "cache_refreshes": 0,
            "cache_invalidations": 0,
            "consul_discovery_requests": 0,
        }

    @staticmethod
    def registration_payload(
        service_name: str,
        service_id: str,
        address: str,
        port: int,
        check_interval: str = "10s",
        check_timeout: str = "5s",
        deregister_after: str = "5m",
    ) -> dict[str, Any]:
        health_host = f"[{address}]" if ":" in address else address
        return {
            "ID": service_id,
            "Name": service_name,
            "Address": address,
            "Port": port,
            "Check": {
                "HTTP": f"http://{health_host}:{port}/health",
                "Interval": check_interval,
                "Timeout": check_timeout,
                "DeregisterCriticalServiceAfter": deregister_after,
            },
        }

    async def register_service(
        self,
        service_name: str,
        service_id: str,
        address: str,
        port: int,
        check_interval: str = "10s",
        check_timeout: str = "5s",
        deregister_after: str = "5m",
    ) -> None:
        payload = self.registration_payload(
            service_name,
            service_id,
            address,
            port,
            check_interval,
            check_timeout,
            deregister_after,
        )
        await self._request(
            "PUT",
            "/v1/agent/service/register",
            json=payload,
        )

    async def deregister_service(self, service_id: str) -> None:
        await self._request(
            "PUT",
            f"/v1/agent/service/deregister/{service_id}",
        )

    async def discover_healthy_instances(
        self, service_name: str
    ) -> list[ServiceInstance]:
        lock = await self._lock_for_service(service_name)
        async with lock:
            now = self._monotonic()
            cached = self._discovery_cache.get(service_name)
            if (
                self._discovery_cache_ttl_seconds > 0
                and cached is not None
                and now < cached[0]
            ):
                self._discovery_metrics["cache_hits"] += 1
                return list(cached[1])

            if cached is not None:
                self._discovery_cache.pop(service_name, None)

            self._discovery_metrics["cache_misses"] += 1
            self._discovery_metrics["consul_discovery_requests"] += 1
            instances = await self._discover_healthy_instances_from_consul(
                service_name
            )
            if self._discovery_cache_ttl_seconds > 0:
                self._discovery_cache[service_name] = (
                    self._monotonic() + self._discovery_cache_ttl_seconds,
                    tuple(instances),
                )
                self._discovery_metrics["cache_refreshes"] += 1
            return instances

    async def invalidate_discovery_cache(self, service_name: str) -> None:
        lock = await self._lock_for_service(service_name)
        async with lock:
            if self._discovery_cache.pop(service_name, None) is not None:
                self._discovery_metrics["cache_invalidations"] += 1

    def discovery_metrics(self) -> dict[str, int | float]:
        hits = self._discovery_metrics["cache_hits"]
        misses = self._discovery_metrics["cache_misses"]
        return {
            **self._discovery_metrics,
            "cache_hit_rate": hits / (hits + misses) if hits + misses else 0.0,
        }

    async def _lock_for_service(self, service_name: str) -> asyncio.Lock:
        async with self._discovery_locks_guard:
            lock = self._discovery_locks.get(service_name)
            if lock is None:
                lock = asyncio.Lock()
                self._discovery_locks[service_name] = lock
            return lock

    async def _discover_healthy_instances_from_consul(
        self, service_name: str
    ) -> list[ServiceInstance]:
        response = await self._request(
            "GET",
            f"/v1/health/service/{quote(service_name, safe='')}",
            params={"passing": "true"},
        )
        try:
            entries = response.json()
            if not isinstance(entries, list):
                raise TypeError("response must be a list")
            instances: list[ServiceInstance] = []
            for entry in entries:
                if not isinstance(entry, dict):
                    raise TypeError("registry entry must be an object")
                service = entry["Service"]
                if not isinstance(service, dict):
                    raise TypeError("registry service must be an object")
                checks = entry["Checks"]
                if not isinstance(checks, list) or not checks:
                    raise TypeError("registry checks must be a non-empty list")
                if any(
                    not isinstance(check, dict)
                    or check.get("Status") != "passing"
                    for check in checks
                ):
                    continue
                instance = ServiceInstance(
                    service_id=service["ID"],
                    service_name=service["Service"],
                    address=service["Address"],
                    port=service["Port"],
                )
                if (
                    not isinstance(instance.service_id, str)
                    or not instance.service_id
                    or instance.service_name != service_name
                    or not isinstance(instance.address, str)
                    or not instance.address
                    or isinstance(instance.port, bool)
                    or not isinstance(instance.port, int)
                    or not 1 <= instance.port <= 65535
                ):
                    raise ValueError("registry service fields are invalid")
                instances.append(instance)
            return instances
        except (KeyError, TypeError, ValueError) as exc:
            raise ConsulError(
                f"Consul returned an invalid health response for {service_name!r}"
            ) from exc

    async def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            response = await self._client.request(
                method,
                f"{self._base_url}{path}",
                **kwargs,
            )
            response.raise_for_status()
            return response
        except httpx.HTTPError as exc:
            raise ConsulError(f"Consul request {method} {path} failed: {exc}") from exc

    async def close(self) -> None:
        if self._owns_client:
            await self._client.aclose()
