from __future__ import annotations

import asyncio
from dataclasses import dataclass
from time import monotonic

from school_discovery.consul import ConsulClient


class FailureDetectionTimeout(TimeoutError):
    """Raised when Consul continues to report a failed instance as healthy."""


@dataclass(frozen=True)
class FailureDetection:
    instance_id: str
    elapsed_seconds: float
    remaining_healthy_instances: int


async def wait_until_instance_unhealthy(
    consul_client: ConsulClient,
    service_name: str,
    instance_id: str,
    timeout_seconds: float,
    poll_interval_seconds: float = 0.25,
) -> FailureDetection:
    if timeout_seconds <= 0:
        raise ValueError("timeout_seconds must be positive")
    if poll_interval_seconds <= 0:
        raise ValueError("poll_interval_seconds must be positive")

    started_at = monotonic()
    deadline = started_at + timeout_seconds
    while True:
        healthy_instances = await consul_client.discover_healthy_instances(
            service_name
        )
        elapsed = monotonic() - started_at
        if all(instance.service_id != instance_id for instance in healthy_instances):
            return FailureDetection(
                instance_id=instance_id,
                elapsed_seconds=elapsed,
                remaining_healthy_instances=len(healthy_instances),
            )

        remaining_time = deadline - monotonic()
        if remaining_time <= 0:
            raise FailureDetectionTimeout(
                f"Instance {instance_id!r} remained healthy in Consul for "
                f"{timeout_seconds:.3f}s"
            )
        await asyncio.sleep(min(poll_interval_seconds, remaining_time))
