"""Deferrable jobs in Redis, shared by the HTTP API (submit, poll, list) and the worker.

Keys:
    gw:job:{id}                  the job, as JSON (expires 7 days after submit)
    gw:queue                     sorted set of job IDs, score = unix time the job is due
    gw:jobs:{tenant}             sorted set of the tenant's job IDs, score = created_at (for listing)
    gw:jobidem:{tenant}:{key}    job ID for an Idempotency-Key (7 days), so a resubmit is a no-op

Job lifecycle:
    queued -> running -> done
                      -> failed     caller error (bad_request, context_window): never retried
                      -> retrying   provider-side error: re-queued with full-jitter backoff
                      -> dead       after JOB_MAX_ATTEMPTS failed attempts

Claiming: a worker owns a job only if its ZREM removed it from gw:queue
(see gateway.worker).
"""

import json
import random
import time
import uuid
from typing import Any

from gateway import redis_client
from gateway.config import BACKOFF_BASE_S, BACKOFF_CAP_S
from gateway.schemas import Ctx

QUEUE_KEY = "gw:queue"
JOB_TTL_S = 7 * 24 * 3600
IDEM_TTL_S = 7 * 24 * 3600

QUEUED, RUNNING, RETRYING, DONE, FAILED, DEAD = "queued", "running", "retrying", "done", "failed", "dead"
STATUSES = (QUEUED, RUNNING, RETRYING, DONE, FAILED, DEAD)


def job_key(job_id: str) -> str:
    return f"gw:job:{job_id}"


def tenant_index_key(tenant: str) -> str:
    return f"gw:jobs:{tenant}"


def _idem_key(tenant: str, key: str) -> str:
    return f"gw:jobidem:{tenant}:{key}"


def compute_backoff(attempt: int) -> float:
    """Full jitter: random(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2^attempt)).

    See AWS "Timeouts, retries and backoff with jitter". Spreading retries over
    the whole window stops failed jobs from retrying in lockstep.
    """
    return random.uniform(0, min(BACKOFF_CAP_S, BACKOFF_BASE_S * 2**attempt))


# --- Storage helpers (used by the API and the worker) ---------------------------


async def load_job(job_id: str) -> dict[str, Any] | None:
    raw = await redis_client.r.get(job_key(job_id))
    return json.loads(raw) if raw else None


async def save_job(job: dict[str, Any]) -> bool:
    """Overwrite an existing job, keeping its TTL. False if the job has expired.

    XX: only if it still exists (KEEPTTL on a missing key would create one with no TTL).
    """
    return bool(await redis_client.r.set(job_key(job["id"]), json.dumps(job), xx=True, keepttl=True))


async def enqueue(job_id: str, run_at: float) -> None:
    await redis_client.r.zadd(QUEUE_KEY, {job_id: run_at})


# --- HTTP side ------------------------------------------------------------------


async def submit(ctx: Ctx, body: dict[str, Any], idempotency_key: str) -> tuple[dict[str, Any] | None, str, bool]:
    """Create and enqueue a job unless this Idempotency-Key was already used.

    Returns (job or None, job_id, duplicate). On a duplicate the job may be None
    for a moment if the first submit hasn't finished storing it yet.
    """
    r = redis_client.r
    job_id = f"job_{uuid.uuid4().hex}"
    idem = _idem_key(ctx.tenant, idempotency_key)

    for _ in range(2):  # second pass only if the key expired between SET and GET
        if await r.set(idem, job_id, nx=True, ex=IDEM_TTL_S):
            break
        existing = await r.get(idem)
        if existing:
            return await load_job(existing), existing, True
    else:
        raise RuntimeError("could not claim idempotency key")

    now = time.time()
    job = {
        "id": job_id,
        "tenant": ctx.tenant,
        "feature": ctx.feature,
        "request_id": ctx.request_id,
        "run_id": ctx.run_id,
        "idempotency_key": idempotency_key,
        "body": body,
        "attempt": 0,
        "status": QUEUED,
        "created_at": now,
        "next_run_at": now,
        "error": None,
        "last_error": None,
        "result": None,
        "provider": None,
        "model": None,
        "cost_usd": 0.0,
    }
    index = tenant_index_key(ctx.tenant)
    async with r.pipeline(transaction=True) as pipe:
        pipe.set(job_key(job_id), json.dumps(job), ex=JOB_TTL_S)
        pipe.zadd(QUEUE_KEY, {job_id: now})
        pipe.zadd(index, {job_id: now})
        pipe.zremrangebyscore(index, "-inf", now - JOB_TTL_S)  # forget jobs that have expired
        pipe.expire(index, JOB_TTL_S)
        await pipe.execute()
    return job, job_id, False


def public_view(job: dict[str, Any]) -> dict[str, Any]:
    """What GET /v1/jobs/{id} returns: everything except the request body."""
    return {k: v for k, v in job.items() if k != "body"}


async def list_jobs(tenant: str, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
    """The tenant's jobs, newest first, optionally filtered by status."""
    r = redis_client.r
    index = tenant_index_key(tenant)
    found: list[dict[str, Any]] = []
    page, start, max_scan = 100, 0, 2000
    while len(found) < limit and start < max_scan:
        ids = await r.zrevrange(index, start, start + page - 1)
        if not ids:
            break
        start += page
        raws = await r.mget([job_key(i) for i in ids])
        for raw in raws:
            if raw is None:
                continue
            job = json.loads(raw)
            if status is None or job["status"] == status:
                found.append(public_view(job))
                if len(found) >= limit:
                    break
    return found


# --- Worker side ----------------------------------------------------------------


async def due(limit: int) -> list[str]:
    """IDs of up to `limit` jobs whose due time is now or earlier, oldest first."""
    return await redis_client.r.zrangebyscore(QUEUE_KEY, "-inf", time.time(), start=0, num=limit)


async def claim(job_id: str) -> bool:
    """Atomic claim: only the caller whose ZREM removes the job from gw:queue owns it."""
    return await redis_client.r.zrem(QUEUE_KEY, job_id) == 1


async def queue_depth() -> int:
    return await redis_client.r.zcard(QUEUE_KEY)
