from __future__ import annotations

import asyncio

import httpx
import pytest

from school_discovery.consul import ServiceInstance
from school_discovery.load_balancer import RoundRobinLoadBalancer


def instance(service_id: str, port: int = 8000) -> ServiceInstance:
    return ServiceInstance(
        service_id=service_id,
        service_name="student-service",
        address="127.0.0.1",
        port=port,
    )


@pytest.mark.asyncio
async def test_round_robin_uses_deterministic_order() -> None:
    balancer = RoundRobinLoadBalancer()
    instances = [instance("student-c"), instance("student-a"), instance("student-b")]

    selected = [
        await balancer.select(instances)
        for _ in range(6)
    ]

    assert [item.service_id for item in selected if item is not None] == [
        "student-a",
        "student-b",
        "student-c",
        "student-a",
        "student-b",
        "student-c",
    ]


@pytest.mark.asyncio
async def test_concurrent_selections_are_race_free_and_even() -> None:
    balancer = RoundRobinLoadBalancer()
    instances = [instance("student-a"), instance("student-b")]

    selected = await asyncio.gather(
        *(balancer.select(instances) for _ in range(40))
    )
    counts = {
        instance_id: sum(item.service_id == instance_id for item in selected if item)
        for instance_id in ("student-a", "student-b")
    }

    assert counts == {"student-a": 20, "student-b": 20}


@pytest.mark.asyncio
async def test_excluded_unhealthy_instance_is_never_selected() -> None:
    balancer = RoundRobinLoadBalancer()
    instances = [instance("student-a"), instance("student-b")]

    selected = [
        await balancer.select(instances, excluded_ids={"student-a"})
        for _ in range(5)
    ]

    assert all(item is not None and item.service_id == "student-b" for item in selected)


@pytest.mark.asyncio
async def test_instance_set_changes_continue_with_available_instances() -> None:
    balancer = RoundRobinLoadBalancer()
    initial = [instance("student-a"), instance("student-b")]
    expanded = [*initial, instance("student-c")]
    reduced = [instance("student-c")]

    first = await balancer.select(initial)
    second = await balancer.select(expanded)
    third = await balancer.select(reduced)

    assert first is not None and first.service_id == "student-a"
    assert second is not None and second.service_id == "student-b"
    assert third is not None and third.service_id == "student-c"
    assert await balancer.select([], excluded_ids=set()) is None


@pytest.mark.asyncio
async def test_selecting_all_excluded_instances_returns_none() -> None:
    balancer = RoundRobinLoadBalancer()
    selected = await balancer.select(
        [instance("student-a")],
        excluded_ids={"student-a"},
    )

    assert selected is None


@pytest.mark.asyncio
async def test_httpx_timeout_is_available_for_retry_handling() -> None:
    async def timeout_handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ReadTimeout("downstream timed out", request=request)

    client = httpx.AsyncClient(transport=httpx.MockTransport(timeout_handler))
    try:
        with pytest.raises(httpx.ReadTimeout):
            await client.get("http://student.test/info")
    finally:
        await client.aclose()
