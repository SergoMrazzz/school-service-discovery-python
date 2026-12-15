from __future__ import annotations

import asyncio

import httpx
import pytest

from school_discovery.performance import (
    RequestSample,
    run_scenario,
    summarize_scenario,
)


def test_scenario_summary_separates_rate_limits_from_failures() -> None:
    summary = summarize_scenario(
        [
            RequestSample(200, 1.0, selected_instance_id="student-a"),
            RequestSample(404, 2.0),
            RequestSample(500, 3.0),
            RequestSample(429, 4.0),
            RequestSample(None, 5.0, error_type="ConnectError"),
        ],
        elapsed_seconds=2.0,
    )

    assert summary["total_requests"] == 5
    assert summary["successful_requests"] == 1
    assert summary["failed_requests"] == 3
    assert summary["application_errors"] == 2
    assert summary["infrastructure_errors"] == 0
    assert summary["transport_errors"] == 1
    assert summary["expected_rate_limited_responses"] == 1
    assert summary["http_status_distribution"] == {
        "200": 1,
        "404": 1,
        "429": 1,
        "500": 1,
        "transport_error:ConnectError": 1,
    }
    assert summary["median_latency_ms"] == 3.0
    assert summary["p95_latency_ms"] == 5.0
    assert summary["p99_latency_ms"] == 5.0
    assert summary["requests_per_second"] == 2.5
    assert summary["student_instance_distribution"] == {"student-a": 1}


@pytest.mark.asyncio
async def test_scenario_respects_concurrency_and_collects_instance_distribution() -> None:
    active_requests = 0
    max_active_requests = 0
    request_number = 0

    async def handler(request: httpx.Request) -> httpx.Response:
        nonlocal active_requests, max_active_requests, request_number
        active_requests += 1
        max_active_requests = max(max_active_requests, active_requests)
        request_number += 1
        instance = "student-a" if request_number % 2 else "student-b"
        await asyncio.sleep(0.001)
        active_requests -= 1
        return httpx.Response(
            200,
            json={"selectedInstanceId": instance},
            request=request,
        )

    async with httpx.AsyncClient(
        transport=httpx.MockTransport(handler),
        timeout=1,
    ) as client:
        samples, elapsed = await run_scenario(
            client,
            url="http://gateway.test/api/grades/student-service",
            request_count=30,
            concurrency=3,
        )

    summary = summarize_scenario(samples, elapsed)
    assert max_active_requests == 3
    assert summary["total_requests"] == 30
    assert summary["successful_requests"] == 30
    assert summary["student_instance_distribution"] == {
        "student-a": 15,
        "student-b": 15,
    }


@pytest.mark.asyncio
async def test_scenario_rejects_non_positive_limits() -> None:
    async with httpx.AsyncClient() as client:
        with pytest.raises(ValueError, match="request_count must be positive"):
            await run_scenario(
                client,
                url="http://gateway.test/",
                request_count=0,
                concurrency=1,
            )
        with pytest.raises(ValueError, match="concurrency must be positive"):
            await run_scenario(
                client,
                url="http://gateway.test/",
                request_count=1,
                concurrency=0,
            )
