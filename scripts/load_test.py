#!/usr/bin/env python3
"""In-process failover benchmark (ASGI transport, stub upstreams).

Simulates a primary provider returning 429 on every request and a
healthy fallback, then reports failover success rate and proxy
overhead. This is NOT a network benchmark: no sockets, no real
provider, fakeredis in-process. For real deployments use
scripts/k6_load_test.js against a running gateway.

Usage: .venv/bin/python scripts/load_test.py [--requests N] [--concurrency C]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import httpx  # noqa: E402
from fakeredis.aioredis import FakeRedis  # noqa: E402

from accounting.auth import generate_api_key, hash_key  # noqa: E402
from accounting.store import Ledger  # noqa: E402
from proxy.app import create_app  # noqa: E402
from proxy.config import Settings  # noqa: E402
from routing.provider import StubProvider  # noqa: E402


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = min(len(ordered) - 1, max(0, int(p / 100 * len(ordered))))
    return ordered[idx]


async def direct_stub_overhead_ms(samples: int = 50) -> float:
    stub = StubProvider("direct")
    payload = {"model": "stub-model", "messages": [{"role": "user", "content": "benchmark prompt"}]}
    start = time.perf_counter()
    await asyncio.gather(*(stub.complete(payload) for _ in range(samples)))
    return (time.perf_counter() - start) / samples * 1000


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--requests", type=int, default=100)
    parser.add_argument("--concurrency", type=int, default=10)
    args = parser.parse_args()

    tmp = tempfile.mkdtemp(prefix="llm-gw-bench-", dir=str(Path.cwd() / ".tmp"))
    ledger = Ledger(str(Path(tmp) / "bench.db"))
    redis_client = FakeRedis(decode_responses=True)
    plain_key = generate_api_key()
    await ledger.create_key(hash_key(plain_key), daily_token_limit=10**9)

    primary = StubProvider("primary-429", failure_status=429)
    fallback = StubProvider("fallback")
    # Breaker threshold huge on purpose: every request must pay the 429
    # attempt so the number measures failover, not circuit-open skips.
    settings = Settings(
        _env_file=None,
        database_path=str(Path(tmp) / "bench.db"),
        breaker_failure_threshold=10**9,
        cache_enabled=True,
    )
    app = create_app(settings=settings, redis_client=redis_client, ledger=ledger,
                     providers=[primary, fallback])

    semaphore = asyncio.Semaphore(args.concurrency)
    latencies: list[float] = []
    successes = 0
    fallbacks = 0

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://bench"
    ) as client:

        async def one(i: int) -> None:
            nonlocal successes, fallbacks
            async with semaphore:
                started = time.perf_counter()
                resp = await client.post(
                    "/v1/chat/completions",
                    json={
                        "model": "stub-model",
                        "messages": [{"role": "user", "content": f"benchmark request {i}"}],
                        "temperature": 0.7,  # non-deterministic: bypasses cache
                    },
                    headers={"Authorization": f"Bearer {plain_key}"},
                )
                latencies.append((time.perf_counter() - started) * 1000)
                if resp.status_code == 200:
                    successes += 1
                if resp.headers.get("x-fallback-used") == "true":
                    fallbacks += 1

        await asyncio.gather(*(one(i) for i in range(args.requests)))

    direct_ms = await direct_stub_overhead_ms()
    mean_ms = statistics.mean(latencies) if latencies else 0.0
    result = {
        "kind": "in-process ASGI benchmark, stub upstreams, fakeredis (not a network benchmark)",
        "requests": args.requests,
        "concurrency": args.concurrency,
        "success_rate": successes / args.requests if args.requests else 0,
        "fallback_rate": fallbacks / args.requests if args.requests else 0,
        "gateway_latency_ms_mean": round(mean_ms, 3),
        "gateway_latency_ms_p95": round(pct(latencies, 95), 3),
        "direct_stub_call_ms_mean": round(direct_ms, 3),
        "proxy_overhead_ms_mean_approx": round(max(0.0, mean_ms - direct_ms), 3),
        "primary_429_attempts": primary.calls,
        "fallback_calls": fallback.calls,
    }
    print(f"{'metric':<38} value")
    for key, value in result.items():
        if key != "kind":
            print(f"{key:<38} {value}")
    print("kind:", result["kind"])
    print(json.dumps(result))
    await redis_client.aclose()
    ledger.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
