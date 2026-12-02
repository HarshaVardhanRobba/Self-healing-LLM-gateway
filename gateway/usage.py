"""Per-run usage totals in Redis, read by GET /v1/usage/{run_id}.

Project 2 enforces its dollar budget from these totals. record_usage() is the
ONE place that writes them; both the chat endpoint and the worker call it for
every successful call that carries a run ID.

Hash gw:usage:{tenant}:{run_id} (expires 7 days after the last call):
    cost_usd            total spend
    calls               all successful calls
    interactive_calls   via POST /v1/chat/completions
    job_calls           via the background worker
    failovers           calls served by a provider other than the class's first choice
"""

import logging
from typing import Literal

from redis.exceptions import RedisError

from gateway import redis_client

log = logging.getLogger("uvicorn.error")

USAGE_TTL_S = 7 * 24 * 3600
Source = Literal["interactive", "job"]


def usage_key(tenant: str, run_id: str) -> str:
    return f"gw:usage:{tenant}:{run_id}"


async def record_usage(
    tenant: str,
    run_id: str | None,
    cost_usd: float,
    *,
    source: Source,
    failover: bool = False,
) -> None:
    """Add one successful call to the run's totals. Never raises: usage must not fail a request."""
    if not run_id:
        return
    key = usage_key(tenant, run_id)
    try:
        async with redis_client.r.pipeline(transaction=True) as pipe:
            pipe.hincrbyfloat(key, "cost_usd", cost_usd)
            pipe.hincrby(key, "calls", 1)
            pipe.hincrby(key, f"{source}_calls", 1)
            if failover:
                pipe.hincrby(key, "failovers", 1)
            pipe.expire(key, USAGE_TTL_S)
            await pipe.execute()
    except (RedisError, OSError) as exc:
        log.warning("usage not recorded for run %s: %s", run_id, exc)


async def get_usage(tenant: str, run_id: str) -> dict | None:
    data = await redis_client.r.hgetall(usage_key(tenant, run_id))
    if not data:
        return None
    return {
        "run_id": run_id,
        "tenant": tenant,
        "cost_usd": float(data.get("cost_usd", 0.0)),
        "calls": int(data.get("calls", 0)),
        "interactive_calls": int(data.get("interactive_calls", 0)),
        "job_calls": int(data.get("job_calls", 0)),
        "failovers": int(data.get("failovers", 0)),
    }
