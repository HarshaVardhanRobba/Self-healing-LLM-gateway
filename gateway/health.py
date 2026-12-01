"""Per-provider sliding health window in Redis.

Each provider has one sorted set, gw:health:{provider}, scored by unix
timestamp. Every provider call adds one member
"{ts}|{uuid}|{outcome}|{latency_ms}"; members older than WINDOW_S are trimmed
on write, and the key expires after WINDOW_S * 5 of silence. Because the data
lives in Redis, it survives a gateway restart and is shared by all replicas.
"""

import logging
import math
import time
import uuid
from collections import Counter

from redis.exceptions import RedisError

from gateway.config import REQUEST_CLASSES, WINDOW_S
from gateway.outcomes import COUNTED_FAILURES
from gateway.redis_client import r

log = logging.getLogger(__name__)


def _key(provider: str) -> str:
    return f"gw:health:{provider}"


async def record(provider: str, outcome: str, latency_ms: float) -> None:
    """Add one call to the provider's window. Never raises."""
    now = time.time()
    member = f"{now:.6f}|{uuid.uuid4().hex[:8]}|{outcome}|{int(latency_ms)}"
    key = _key(provider)
    try:
        pipe = r.pipeline(transaction=True)
        pipe.zadd(key, {member: now})
        pipe.zremrangebyscore(key, "-inf", f"({now - WINDOW_S}")
        pipe.expire(key, WINDOW_S * 5)
        await pipe.execute()
    except (RedisError, OSError, RuntimeError) as exc:
        # Health stats are best effort: a Redis outage must not fail the user's request.
        log.warning("health.record failed provider=%s outcome=%s: %s", provider, outcome, exc)


def _percentile(sorted_values: list[int], p: float) -> int | None:
    """Nearest-rank percentile on an already sorted list."""
    if not sorted_values:
        return None
    rank = max(1, math.ceil(p / 100 * len(sorted_values)))
    return sorted_values[rank - 1]


async def snapshot(provider: str, since: float | None = None) -> dict:
    """Stats for calls in [max(now - WINDOW_S, since or 0), now]."""
    now = time.time()
    lo = max(now - WINDOW_S, since or 0)
    members = await r.zrangebyscore(_key(provider), lo, now)

    by_outcome: Counter[str] = Counter()
    latencies: list[int] = []
    for m in members:
        try:
            _ts, _uid, outcome, latency = m.split("|")
            latencies.append(int(latency))
        except ValueError:
            log.warning("health: skipping malformed member %r", m)
            continue
        by_outcome[outcome] += 1

    total = sum(by_outcome.values())
    failures = sum(n for o, n in by_outcome.items() if o in COUNTED_FAILURES)
    latencies.sort()
    return {
        "provider": provider,
        "window_s": WINDOW_S,
        "total": total,
        "error_rate": failures / total if total else 0.0,
        "p50_ms": _percentile(latencies, 50),
        "p95_ms": _percentile(latencies, 95),
        "p99_ms": _percentile(latencies, 99),
        "by_outcome": dict(by_outcome),
    }


def _providers() -> list[str]:
    seen: dict[str, None] = {}
    for cls in REQUEST_CLASSES.values():
        for dep in cls.deployments:
            seen.setdefault(dep.provider, None)
    return list(seen)


async def all_snapshots() -> dict:
    return {p: await snapshot(p) for p in _providers()}
