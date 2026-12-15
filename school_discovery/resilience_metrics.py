from __future__ import annotations

import asyncio
import math
from collections import defaultdict, deque


class ResilienceMetrics:
    """Bounded, process-local counters and latency samples for resilience flows."""

    def __init__(self, *, latency_sample_limit: int = 5000) -> None:
        if latency_sample_limit < 1:
            raise ValueError("latency_sample_limit must be positive")
        self._lock = asyncio.Lock()
        self._counts: dict[str, dict[str, int]] = defaultdict(dict)
        self._total_latency_ms: dict[str, float] = defaultdict(float)
        self._latency_samples: dict[str, deque[float]] = {}
        self._call_counts: dict[str, int] = defaultdict(int)
        self._failed_calls: dict[str, int] = defaultdict(int)
        self._latency_sample_limit = latency_sample_limit

    async def record_operation(
        self,
        dependency: str,
        *,
        succeeded: bool,
        duration_ms: float,
    ) -> None:
        async with self._lock:
            self._call_counts[dependency] += 1
            if not succeeded:
                self._failed_calls[dependency] += 1
            self._total_latency_ms[dependency] += duration_ms
            samples = self._latency_samples.setdefault(
                dependency,
                deque(maxlen=self._latency_sample_limit),
            )
            samples.append(duration_ms)

    async def increment(
        self,
        dependency: str,
        metric: str,
        *,
        amount: int = 1,
    ) -> None:
        if amount < 0:
            raise ValueError("amount must not be negative")
        async with self._lock:
            counters = self._counts[dependency]
            counters[metric] = counters.get(metric, 0) + amount

    async def record_fallback(self, dependency: str, reason: str) -> None:
        async with self._lock:
            counters = self._counts[dependency]
            counters["fallback_activations"] = (
                counters.get("fallback_activations", 0) + 1
            )
            reasons = self._counts[f"{dependency}:fallback_reasons"]
            reasons[reason] = reasons.get(reason, 0) + 1

    async def snapshot(self) -> dict[str, object]:
        async with self._lock:
            dependencies = set(self._counts) | set(self._call_counts)
            result: dict[str, object] = {}
            for dependency in sorted(dependencies):
                if dependency.endswith(":fallback_reasons"):
                    continue
                samples = sorted(self._latency_samples.get(dependency, ()))
                calls = self._call_counts.get(dependency, 0)
                failed = self._failed_calls.get(dependency, 0)
                p95_index = max(0, math.ceil(len(samples) * 0.95) - 1)
                result[dependency] = {
                    "calls": calls,
                    "successes": calls - failed,
                    "failures": failed,
                    "failure_rate_percent": round(
                        failed * 100.0 / calls if calls else 0.0,
                        2,
                    ),
                    "average_latency_ms": round(
                        self._total_latency_ms.get(dependency, 0.0) / calls
                        if calls
                        else 0.0,
                        3,
                    ),
                    "p95_latency_ms": round(
                        samples[p95_index] if samples else 0.0,
                        3,
                    ),
                    "counters": dict(
                        sorted(self._counts.get(dependency, {}).items())
                    ),
                }
            fallback_reasons = {
                dependency.removesuffix(":fallback_reasons"): dict(
                    sorted(counters.items())
                )
                for dependency, counters in self._counts.items()
                if dependency.endswith(":fallback_reasons")
            }
            return {
                "process_local": True,
                "latency_sample_limit": self._latency_sample_limit,
                "dependencies": result,
                "fallback_reasons": fallback_reasons,
            }
