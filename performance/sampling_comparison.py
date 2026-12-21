from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import time
from collections.abc import Sequence

import httpx
from fastapi import FastAPI
from httpx import ASGITransport
from opentelemetry.sdk.trace.export.in_memory_span_exporter import (
    InMemorySpanExporter,
)

from school_discovery.config import Settings
from school_discovery.tracing import configure_tracing


async def measure(probability: float, requests: int, concurrency: int) -> dict[str, object]:
    exporter = InMemorySpanExporter()
    settings = Settings(
        _env_file=None,
        service_name="sampling-probe",
        otel_tracing_enabled=True,
        otel_traces_sampler_probability=probability,
    )
    runtime = configure_tracing(
        settings,
        "sampling-probe",
        f"sampling-probe-{probability}",
        span_exporter=exporter,
    )
    app = FastAPI()
    runtime.instrument_fastapi(app)

    @app.get("/probe")
    async def probe() -> dict[str, str]:
        await asyncio.sleep(0)
        return {"status": "ok"}

    client = httpx.AsyncClient(
        transport=ASGITransport(app=app),
        base_url="http://sampling.test",
    )
    runtime.instrument_httpx_client(client)
    semaphore = asyncio.Semaphore(concurrency)
    latencies: list[float] = []

    async def request_once() -> None:
        async with semaphore:
            started = time.perf_counter()
            response = await client.get("/probe")
            latencies.append((time.perf_counter() - started) * 1000)
            response.raise_for_status()

    try:
        for _ in range(10):
            warmup_response = await client.get("/probe")
            warmup_response.raise_for_status()
        exporter.clear()
        latencies.clear()
        await asyncio.gather(*(request_once() for _ in range(requests)))
        spans = exporter.get_finished_spans()
    finally:
        runtime.shutdown()
        await client.aclose()

    ordered_latencies = sorted(latencies)
    p95_index = max(0, int(len(ordered_latencies) * 0.95) - 1)
    root_traces = sum(span.parent is None for span in spans)
    return {
        "sampling_probability": probability,
        "total_requests": requests,
        "recorded_root_traces": root_traces,
        "exported_spans": len(spans),
        "observed_trace_fraction": round(root_traces / requests, 4),
        "mean_request_latency_ms": round(statistics.fmean(latencies), 3),
        "p95_request_latency_ms": round(ordered_latencies[p95_index], 3),
        "measurement_scope": "in-process FastAPI/HTTPX with in-memory exporter",
    }


async def run_comparison(requests: int, concurrency: int) -> list[dict[str, object]]:
    return [
        await measure(probability, requests, concurrency)
        for probability in (1.0, 0.5, 0.1)
    ]


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Compare local OpenTelemetry sampling without Docker or network services."
    )
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=5)
    args = parser.parse_args(argv)
    if not 1 <= args.requests <= 10000:
        parser.error("--requests must be between 1 and 10000")
    if not 1 <= args.concurrency <= 20:
        parser.error("--concurrency must be between 1 and 20")
    return args


def main(argv: Sequence[str] | None = None) -> None:
    args = parse_args(argv)
    results = asyncio.run(run_comparison(args.requests, args.concurrency))
    print(json.dumps(results, indent=2))


if __name__ == "__main__":
    main()
