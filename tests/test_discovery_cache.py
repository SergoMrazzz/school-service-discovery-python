from __future__ import annotations

import asyncio
import json
import time
from collections.abc import Callable

import httpx
import pytest

from school_discovery.consul import ConsulClient, ConsulError, ServiceInstance


def registry_entry(
    instance_id: str,
    port: int,
    status: str = "passing",
    service_name: str = "student-service",
) -> dict:
    return {
        "Service": {
            "ID": instance_id,
            "Service": service_name,
            "Address": "127.0.0.1",
            "Port": port,
        },
        "Checks": [{"Status": status}],
    }


class FakeClock:
    def __init__(self) -> None:
        self.value = 100.0

    def __call__(self) -> float:
        return self.value

    def advance(self, seconds: float) -> None:
        self.value += seconds


def create_consul(
    handler: Callable[[httpx.Request], httpx.Response],
    *,
    ttl: float = 0,
    clock: Callable[[], float] = time.monotonic,
) -> tuple[ConsulClient, httpx.AsyncClient]:
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    consul = ConsulClient(
        "http://consul.test:8500",
        client=http_client,
        discovery_cache_ttl_seconds=ttl,
        monotonic=clock,
    )
    return consul, http_client


@pytest.mark.asyncio
async def test_cache_hit_and_monotonic_ttl_expiration() -> None:
    clock = FakeClock()
    registry = [registry_entry("student-before-expiry", 8101)]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=registry)

    consul, http_client = create_consul(handler, ttl=5, clock=clock)
    try:
        first = await consul.discover_healthy_instances("student-service")
        registry[:] = [registry_entry("student-after-expiry", 8102)]
        second = await consul.discover_healthy_instances("student-service")
        clock.advance(5)
        third = await consul.discover_healthy_instances("student-service")

        assert first[0].service_id == second[0].service_id
        assert third[0].service_id == "student-after-expiry"
        assert calls == 2
        assert consul.discovery_metrics() == {
            "cache_hits": 1,
            "cache_misses": 2,
            "cache_refreshes": 2,
            "cache_invalidations": 0,
            "consul_discovery_requests": 2,
            "cache_hit_rate": 1 / 3,
        }
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_concurrent_misses_are_coalesced_per_service() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=[registry_entry("student-a", 8101)])

    consul, http_client = create_consul(handler, ttl=10)
    try:
        results = await asyncio.gather(
            *(
                consul.discover_healthy_instances("student-service")
                for _ in range(25)
            )
        )

        assert calls == 1
        assert all(result == results[0] for result in results)
        assert consul.discovery_metrics()["cache_misses"] == 1
        assert consul.discovery_metrics()["cache_hits"] == 24
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_cache_entries_are_isolated_by_logical_service_name() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        service_name = request.url.path.rsplit("/", 1)[-1]
        calls.append(service_name)
        return httpx.Response(
            200,
            json=[
                registry_entry(
                    f"{service_name}-instance",
                    8101,
                    service_name=service_name,
                )
            ],
        )

    consul, http_client = create_consul(handler, ttl=30)
    try:
        student = await consul.discover_healthy_instances("student-service")
        grade = await consul.discover_healthy_instances("grade-service")
        student_cached = await consul.discover_healthy_instances("student-service")

        assert student[0].service_name == "student-service"
        assert grade[0].service_name == "grade-service"
        assert student_cached == student
        assert calls == ["student-service", "grade-service"]
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_explicit_invalidation_refreshes_dynamic_instance_set() -> None:
    registry = [registry_entry("student-old", 8101)]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=registry)

    consul, http_client = create_consul(handler, ttl=30)
    try:
        first = await consul.discover_healthy_instances("student-service")
        registry[:] = [registry_entry("student-recovered", 8102)]
        cached = await consul.discover_healthy_instances("student-service")
        await consul.invalidate_discovery_cache("student-service")
        refreshed = await consul.discover_healthy_instances("student-service")

        assert first[0].service_id == "student-old"
        assert cached[0].service_id == "student-old"
        assert refreshed[0].service_id == "student-recovered"
        assert calls == 2
        assert consul.discovery_metrics()["cache_invalidations"] == 1
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_registry_failures_are_not_cached() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        if calls == 1:
            return httpx.Response(503, request=request)
        return httpx.Response(200, json=[registry_entry("student-a", 8101)])

    consul, http_client = create_consul(handler, ttl=30)
    try:
        with pytest.raises(ConsulError, match="Consul request GET"):
            await consul.discover_healthy_instances("student-service")
        instances = await consul.discover_healthy_instances("student-service")

        assert instances[0].service_id == "student-a"
        assert calls == 2
        metrics = consul.discovery_metrics()
        assert metrics["cache_refreshes"] == 1
        assert metrics["consul_discovery_requests"] == 2
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_unhealthy_transition_and_recovery_are_seen_after_ttl() -> None:
    clock = FakeClock()
    registry = [registry_entry("student-a", 8101)]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=registry)

    consul, http_client = create_consul(handler, ttl=3, clock=clock)
    try:
        initial = await consul.discover_healthy_instances("student-service")
        registry[:] = [registry_entry("student-a", 8101, "critical")]
        before_expiry = await consul.discover_healthy_instances("student-service")
        clock.advance(3)
        unhealthy = await consul.discover_healthy_instances("student-service")
        registry[:] = [registry_entry("student-a-recovered", 8102)]
        clock.advance(3)
        recovered = await consul.discover_healthy_instances("student-service")

        assert [instance.service_id for instance in initial] == ["student-a"]
        assert [instance.service_id for instance in before_expiry] == ["student-a"]
        assert unhealthy == []
        assert [instance.service_id for instance in recovered] == [
            "student-a-recovered"
        ]
        assert calls == 3
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_unhealthy_instances_are_not_cached_as_healthy() -> None:
    registry = [
        registry_entry("student-passing", 8101),
        registry_entry("student-critical", 8102, "critical"),
    ]
    consul, http_client = create_consul(
        lambda request: httpx.Response(200, json=registry), ttl=30
    )
    try:
        instances = await consul.discover_healthy_instances("student-service")
        assert [instance.service_id for instance in instances] == ["student-passing"]
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_zero_ttl_disables_cache_for_comparison() -> None:
    registry = [registry_entry("student-a", 8101)]
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(200, json=registry)

    consul, http_client = create_consul(handler, ttl=0)
    try:
        first = await consul.discover_healthy_instances("student-service")
        registry[:] = [registry_entry("student-b", 8102)]
        second = await consul.discover_healthy_instances("student-service")

        assert first[0].service_id == "student-a"
        assert second[0].service_id == "student-b"
        assert calls == 2
        assert consul.discovery_metrics()["cache_hit_rate"] == 0
    finally:
        await http_client.aclose()


@pytest.mark.asyncio
async def test_comparison_measures_requests_hit_rate_and_mock_latency() -> None:
    request_count = 12

    async def run_scenario(ttl: float) -> tuple[dict[str, int | float], float]:
        calls = 0

        def handler(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            time.sleep(0.002)
            return httpx.Response(200, json=[registry_entry("student-a", 8101)])

        consul, http_client = create_consul(handler, ttl=ttl)
        started = time.perf_counter()
        try:
            for _ in range(request_count):
                await consul.discover_healthy_instances("student-service")
            elapsed_ms = (time.perf_counter() - started) * 1000
            metrics = consul.discovery_metrics()
            assert metrics["consul_discovery_requests"] == calls
            return metrics, elapsed_ms
        finally:
            await http_client.aclose()

    uncached_metrics, uncached_ms = await run_scenario(0)
    cached_metrics, cached_ms = await run_scenario(1)

    assert uncached_metrics["consul_discovery_requests"] == request_count
    assert cached_metrics["consul_discovery_requests"] == 1
    assert uncached_metrics["cache_hit_rate"] == 0
    assert cached_metrics["cache_hit_rate"] == (request_count - 1) / request_count
    print(
        "DISCOVERY_CACHE_COMPARISON "
        + json.dumps(
            {
                "requests": request_count,
                "without_cache": {
                    "consul_requests": uncached_metrics[
                        "consul_discovery_requests"
                    ],
                    "cache_hit_rate": uncached_metrics["cache_hit_rate"],
                    "elapsed_ms": round(uncached_ms, 3),
                },
                "with_cache": {
                    "consul_requests": cached_metrics[
                        "consul_discovery_requests"
                    ],
                    "cache_hit_rate": cached_metrics["cache_hit_rate"],
                    "elapsed_ms": round(cached_ms, 3),
                },
                "latency_scope": "in-process MockTransport with 2ms simulated registry delay",
            },
            sort_keys=True,
        )
    )


@pytest.mark.asyncio
async def test_cache_returns_detached_lists() -> None:
    consul, http_client = create_consul(
        lambda request: httpx.Response(
            200, json=[registry_entry("student-a", 8101)]
        ),
        ttl=30,
    )
    try:
        first = await consul.discover_healthy_instances("student-service")
        first.clear()
        second = await consul.discover_healthy_instances("student-service")
        assert len(second) == 1
        assert isinstance(second[0], ServiceInstance)
    finally:
        await http_client.aclose()
