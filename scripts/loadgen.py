"""Steady open-loop load against the gateway: N requests/sec for a fixed time.

Usage:
    python scripts/loadgen.py                      # 5 req/s for 600 s, class "fast"
    python scripts/loadgen.py --rps 5 --seconds 600 --request-class smart --out bench/run/requests.jsonl

Requests are started on a fixed schedule whether or not earlier ones have
finished (open loop), so a slow provider shows up as latency and errors, not
as a lower request rate. Each request is a tiny prompt with max_tokens=20.
Uses the "loadtest" tenant key from GATEWAY_KEYS in .env.

Prints availability (share of 200s), latency percentiles and which providers
served the traffic. With --out, writes one JSON line per request for
scripts/bench_report.py.
"""

import argparse
import asyncio
import json
import math
import time
import uuid
from collections import Counter
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
PROMPTS = [
    "Reply with the single word ok.",
    "Say hi.",
    "What is 2+2? Answer with a number.",
    "Name one color.",
]


def loadtest_key() -> str:
    for entry in (dotenv_values(ROOT / ".env").get("GATEWAY_KEYS") or "").split(","):
        tenant, _, key = entry.strip().partition(":")
        if tenant == "loadtest" and key:
            return key
    raise SystemExit("No loadtest key found in GATEWAY_KEYS in .env")


def percentile(sorted_values: list[float], p: float) -> float | None:
    """Nearest-rank percentile."""
    if not sorted_values:
        return None
    return sorted_values[max(1, math.ceil(p / 100 * len(sorted_values))) - 1]


async def one_request(client: httpx.AsyncClient, i: int, args, results: list[dict], out) -> None:
    started = time.time()
    t0 = time.perf_counter()
    rec: dict = {"i": i, "t": started}
    try:
        resp = await client.post(
            "/v1/chat/completions",
            json={"model": args.request_class, "messages": [{"role": "user", "content": PROMPTS[i % len(PROMPTS)]}],
                  "max_tokens": args.max_tokens},
            headers={"X-Request-Id": str(uuid.uuid4())},
        )
        rec["status"] = resp.status_code
        rec["provider"] = resp.headers.get("X-Gateway-Provider")
        rec["cost_usd"] = float(resp.headers.get("X-Gateway-Cost-USD") or 0)
        if resp.status_code != 200:
            try:
                rec["error"] = resp.json()["error"]["code"]
            except Exception:  # noqa: BLE001
                rec["error"] = resp.text[:100]
    except httpx.HTTPError as exc:
        rec["status"] = 0
        rec["error"] = type(exc).__name__
    rec["latency_s"] = round(time.perf_counter() - t0, 4)
    results.append(rec)
    if out:
        out.write(json.dumps(rec) + "\n")
        out.flush()


def summarize(results: list[dict], title: str = "overall") -> dict:
    total = len(results)
    ok = sum(1 for r in results if r["status"] == 200)
    lat = sorted(r["latency_s"] for r in results)
    return {
        "window": title,
        "requests": total,
        "availability": ok / total if total else None,
        "p50_s": percentile(lat, 50),
        "p95_s": percentile(lat, 95),
        "p99_s": percentile(lat, 99),
        "providers": dict(Counter(r.get("provider") or "-" for r in results if r["status"] == 200)),
        "errors": dict(Counter(f"{r['status']} {r.get('error', '')}".strip() for r in results if r["status"] != 200)),
        "cost_usd": sum(r.get("cost_usd", 0) for r in results),
    }


def print_summary(s: dict) -> None:
    avail = "n/a" if s["availability"] is None else f"{s['availability']:.2%}"
    p95 = "n/a" if s["p95_s"] is None else f"{s['p95_s']:.2f}s"
    print(f"[{s['window']}] requests={s['requests']} availability={avail} p50={s['p50_s']}s p95={p95} "
          f"p99={s['p99_s']}s cost=${s['cost_usd']:.4f}")
    print(f"    served by: {s['providers']}")
    if s["errors"]:
        print(f"    errors: {s['errors']}")


async def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--rps", type=float, default=5)
    ap.add_argument("--seconds", type=float, default=600)
    ap.add_argument("--request-class", default="fast", help="fast | smart | bulk (default fast)")
    ap.add_argument("--max-tokens", type=int, default=20)
    ap.add_argument("--base-url", default="http://localhost:8000")
    ap.add_argument("--feature", default="loadtest")
    ap.add_argument("--timeout", type=float, default=120, help="client timeout per request, seconds")
    ap.add_argument("--out", type=Path, help="write one JSON line per request here")
    ap.add_argument("--progress", type=float, default=30, help="print a progress line every N seconds (0 = off)")
    args = ap.parse_args()

    headers = {"Authorization": f"Bearer {loadtest_key()}", "X-Feature": args.feature}
    out = None
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        out = args.out.open("w", encoding="utf-8")

    results: list[dict] = []
    n = int(args.rps * args.seconds)
    interval = 1 / args.rps
    limits = httpx.Limits(max_connections=1000, max_keepalive_connections=100)
    print(f"loadgen: {n} requests, {args.rps}/s for {args.seconds:.0f}s, class={args.request_class}, "
          f"max_tokens={args.max_tokens} -> {args.base_url}", flush=True)

    async with httpx.AsyncClient(base_url=args.base_url, headers=headers, timeout=args.timeout, limits=limits) as client:
        start = time.perf_counter()
        tasks = []
        next_progress = args.progress
        for i in range(n):
            delay = start + i * interval - time.perf_counter()
            if delay > 0:
                await asyncio.sleep(delay)
            tasks.append(asyncio.create_task(one_request(client, i, args, results, out)))
            elapsed = time.perf_counter() - start
            if args.progress and elapsed >= next_progress:
                recent = [r for r in results if r["t"] >= time.time() - args.progress]
                s = summarize(recent, f"t+{elapsed:.0f}s last {args.progress:.0f}s")
                print_summary(s)
                next_progress += args.progress
        await asyncio.gather(*tasks)

    if out:
        out.close()
    print_summary(summarize(results))


if __name__ == "__main__":
    asyncio.run(main())
