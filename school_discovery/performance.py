from __future__ import annotations

import asyncio
import math
import time
from collections import Counter
from dataclasses import dataclass

import httpx


@dataclass(frozen=True)
class RequestSample:
    status_code: int | None
    latency_ms: float
    error_type: str | None = None
    selected_instance_id: str | None = None


def _percentile(values: list[float], percentile: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = max(0, math.ceil(len(ordered) * percentile) - 1)
    return ordered[index]


def summarize_scenario(
    samples: list[RequestSample],
    elapsed_seconds: float,
) -> dict[str, object]:
    statuses: Counter[str] = Counter()
    selections: Counter[str] = Counter()
    application_errors = 0
    infrastructure_errors = 0
    expected_rate_limited = 0
    transport_errors = 0

    for sample in samples:
        if sample.status_code is None:
            statuses[f"transport_error:{sample.error_type or 'unknown'}"] += 1
            transport_errors += 1
        else:
            statuses[str(sample.status_code)] += 1
            if sample.status_code == 429:
                expected_rate_limited += 1
            elif 200 <= sample.status_code < 400:
                pass
            elif sample.status_code == 500 or 400 <= sample.status_code < 500:
                application_errors += 1
            else:
                infrastructure_errors += 1

        if sample.selected_instance_id:
            selections[sample.selected_instance_id] += 1

    successful = sum(
        sample.status_code is not None
        and 200 <= sample.status_code < 400
        for sample in samples
    )
    failed = application_errors + infrastructure_errors + transport_errors
    latencies = [sample.latency_ms for sample in samples]
    duration = max(elapsed_seconds, 1e-9)
    return {
        "total_requests": len(samples),
        "successful_requests": successful,
        "failed_requests": failed,
        "application_errors": application_errors,
        "infrastructure_errors": infrastructure_errors,
        "transport_errors": transport_errors,
        "expected_rate_limited_responses": expected_rate_limited,
        "http_status_distribution": dict(sorted(statuses.items())),
        "average_latency_ms": round(sum(latencies) / len(latencies), 3)
        if latencies
        else 0.0,
        "median_latency_ms": round(_percentile(latencies, 0.50), 3),
        "p95_latency_ms": round(_percentile(latencies, 0.95), 3),
        "p99_latency_ms": round(_percentile(latencies, 0.99), 3),
        "requests_per_second": round(len(samples) / duration, 3),
        "successful_requests_per_second": round(successful / duration, 3),
        "elapsed_seconds": round(elapsed_seconds, 3),
        "student_instance_distribution": dict(sorted(selections.items())),
    }


async def run_scenario(
    client: httpx.AsyncClient,
    *,
    url: str,
    request_count: int,
    concurrency: int,
) -> tuple[list[RequestSample], float]:
    if request_count <= 0:
        raise ValueError("request_count must be positive")
    if concurrency <= 0:
        raise ValueError("concurrency must be positive")

    semaphore = asyncio.Semaphore(concurrency)
    started_ns = time.perf_counter_ns()

    async def send_one() -> RequestSample:
        request_started_ns = time.perf_counter_ns()
        async with semaphore:
            try:
                response = await client.get(url)
            except httpx.HTTPError as exc:
                elapsed_ms = (
                    time.perf_counter_ns() - request_started_ns
                ) / 1_000_000
                return RequestSample(
                    status_code=None,
                    latency_ms=elapsed_ms,
                    error_type=type(exc).__name__,
                )

        elapsed_ms = (time.perf_counter_ns() - request_started_ns) / 1_000_000
        selected_instance_id: str | None = None
        try:
            payload = response.json()
        except ValueError:
            payload = None
        if isinstance(payload, dict):
            candidate = payload.get("selectedInstanceId")
            if isinstance(candidate, str):
                selected_instance_id = candidate
        return RequestSample(
            status_code=response.status_code,
            latency_ms=elapsed_ms,
            selected_instance_id=selected_instance_id,
        )

    samples = await asyncio.gather(
        *(send_one() for _ in range(request_count))
    )
    elapsed_seconds = (time.perf_counter_ns() - started_ns) / 1_000_000_000
    return list(samples), elapsed_seconds
