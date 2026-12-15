from __future__ import annotations

import argparse
import asyncio
import json
from urllib.parse import urljoin

import httpx

from school_discovery.performance import run_scenario, summarize_scenario


DEFAULT_SCENARIOS = (20, 100, 500, 1000)


async def run_benchmarks(args: argparse.Namespace) -> dict[str, object]:
    base_url = args.base_url.rstrip("/") + "/"
    endpoint = args.endpoint.lstrip("/")
    full_url = urljoin(base_url, endpoint)
    if not args.endpoint.startswith("/"):
        raise ValueError("--endpoint must start with '/'")

    timeout = httpx.Timeout(
        connect=args.timeout,
        read=args.timeout,
        write=args.timeout,
        pool=args.timeout,
    )
    limits = httpx.Limits(
        max_connections=args.concurrency,
        max_keepalive_connections=args.concurrency,
    )
    scenario_results: list[dict[str, object]] = []
    async with httpx.AsyncClient(
        timeout=timeout,
        limits=limits,
        trust_env=False,
    ) as client:
        metrics_response = await client.get(urljoin(base_url, "_internal/metrics"))
        metrics_response.raise_for_status()
        gateway_metrics = metrics_response.json()
        rate_limit = gateway_metrics.get("rate_limit", {})

        for request_count in args.scenarios:
            samples, elapsed = await run_scenario(
                client,
                url=full_url,
                request_count=request_count,
                concurrency=args.concurrency,
            )
            result = summarize_scenario(samples, elapsed)
            result["scenario_requests"] = request_count
            scenario_results.append(result)

    return {
        "base_url": args.base_url.rstrip("/"),
        "endpoint": args.endpoint,
        "concurrency_limit": args.concurrency,
        "gateway_rate_limit": rate_limit,
        "rate_limited_responses_are_expected_and_reported_separately": True,
        "scenarios": scenario_results,
    }


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Run bounded asynchronous HTTPX load scenarios against the Gateway."
    )
    parser.add_argument(
        "--base-url",
        default="http://127.0.0.1:8080",
        help="Gateway origin; use test-performance.ps1 for an isolated benchmark Gateway.",
    )
    parser.add_argument(
        "--endpoint",
        default="/api/grades/student-service",
        help="GET endpoint returning selectedInstanceId for student distribution.",
    )
    parser.add_argument(
        "--concurrency",
        type=int,
        default=25,
        help="Maximum concurrent HTTP requests.",
    )
    parser.add_argument(
        "--scenarios",
        type=int,
        nargs="+",
        default=list(DEFAULT_SCENARIOS),
        help="Request counts to run (default: 20 100 500 1000).",
    )
    parser.add_argument("--timeout", type=float, default=8.0)
    args = parser.parse_args()
    if args.concurrency < 1:
        parser.error("--concurrency must be at least 1")
    if args.timeout <= 0:
        parser.error("--timeout must be positive")
    if not args.scenarios or any(count < 1 for count in args.scenarios):
        parser.error("--scenarios must contain positive request counts")
    if not args.endpoint.startswith("/"):
        parser.error("--endpoint must start with '/'")
    return args


def main() -> None:
    args = parse_args()
    try:
        results = asyncio.run(run_benchmarks(args))
    except httpx.HTTPError as exc:
        raise SystemExit(f"Performance test could not complete: {type(exc).__name__}") from exc
    print(json.dumps(results, indent=2, sort_keys=True))


if __name__ == "__main__":
    main()
