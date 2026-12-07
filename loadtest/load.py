"""Small async load generator for the gateway.

Usage: python loadtest/load.py --url http://localhost:8000 --seconds 20 --concurrency 64

Each worker loop sends requests back to back with a rotating API key and model,
then the script prints throughput, latency percentiles and a status breakdown.
"""
import argparse
import asyncio
import collections
import itertools
import json
import random
import time

import httpx

PROMPTS = [
    "translate this sentence into hindi",
    "summarise the quarterly report in three bullet points",
    "what is the weather like in pune today",
    "convert this text to speech in a calm voice",
]


def percentile(sorted_values: list[float], q: float) -> float:
    if not sorted_values:
        return 0.0
    index = min(len(sorted_values) - 1, int(q * len(sorted_values)))
    return sorted_values[index]


async def worker(client, url, keys, deadline, latencies, statuses):
    key_cycle = itertools.cycle(keys)
    while time.perf_counter() < deadline:
        key = next(key_cycle)
        body = {"model": random.choice(["small", "medium", "large"]), "prompt": random.choice(PROMPTS)}
        started = time.perf_counter()
        try:
            r = await client.post(f"{url}/v1/infer", json=body, headers={"x-api-key": key})
            status = r.status_code
        except httpx.HTTPError:
            status = 0
        latencies[status].append((time.perf_counter() - started) * 1000)
        statuses[status] += 1


async def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--url", default="http://localhost:8000")
    parser.add_argument("--seconds", type=float, default=20)
    parser.add_argument("--concurrency", type=int, default=64)
    parser.add_argument("--keys", default="demo-key", help="comma separated API keys")
    args = parser.parse_args()

    latencies: dict[int, list[float]] = collections.defaultdict(list)
    statuses: collections.Counter = collections.Counter()
    limits = httpx.Limits(max_connections=args.concurrency, max_keepalive_connections=args.concurrency)
    async with httpx.AsyncClient(limits=limits, timeout=10) as client:
        started = time.perf_counter()
        deadline = started + args.seconds
        await asyncio.gather(
            *[
                worker(client, args.url, args.keys.split(","), deadline, latencies, statuses)
                for _ in range(args.concurrency)
            ]
        )
        elapsed = time.perf_counter() - started

    total = sum(statuses.values())
    ok = sorted(latencies.get(200, []))
    report = {
        "seconds": round(elapsed, 1),
        "concurrency": args.concurrency,
        "total_requests": total,
        "requests_per_second": round(total / elapsed, 1),
        "status_counts": dict(sorted(statuses.items())),
        "ok_latency_ms": {
            "p50": round(percentile(ok, 0.50), 1),
            "p95": round(percentile(ok, 0.95), 1),
            "p99": round(percentile(ok, 0.99), 1),
        },
    }
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    asyncio.run(main())
