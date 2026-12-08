from __future__ import annotations

import asyncio
from collections.abc import Sequence

from school_discovery.consul import ServiceInstance


class RoundRobinLoadBalancer:
    """Select healthy instances in stable order, safely across concurrent calls."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._last_instance_id: str | None = None

    async def select(
        self,
        instances: Sequence[ServiceInstance],
        excluded_ids: set[str] | None = None,
    ) -> ServiceInstance | None:
        excluded = excluded_ids or set()
        ordered = sorted(
            (instance for instance in instances if instance.service_id not in excluded),
            key=lambda instance: instance.service_id,
        )
        if not ordered:
            return None

        async with self._lock:
            next_index = 0
            if self._last_instance_id is not None:
                for index, instance in enumerate(ordered):
                    if instance.service_id > self._last_instance_id:
                        next_index = index
                        break
                else:
                    if self._last_instance_id in {
                        instance.service_id for instance in ordered
                    }:
                        next_index = 0
                    elif ordered[0].service_id < self._last_instance_id:
                        next_index = 0
            selected = ordered[next_index]
            self._last_instance_id = selected.service_id
            return selected
