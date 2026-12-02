"""Background worker for deferrable jobs (POST /v1/jobs).

Run with: python -m gateway.worker

Every WORKER_POLL_S it reads due job IDs from gw:queue and claims each one by
removing it (ZREM). ZREM is atomic, so when two workers see the same job only
the one whose ZREM returns 1 runs it. Claimed jobs run through the SAME router
as interactive calls, so breakers, failover and hedging all apply, at most
WORKER_CONCURRENCY at a time. It fetches at most as many jobs as it has free
slots (up to WORKER_BATCH), so a claimed job never waits in memory.

    success                                  -> done, with result, provider, model, cost
    all providers degraded / FAILOVER_ON     -> attempt += 1; retrying, re-queued at
                                                now + compute_backoff(attempt); dead after
                                                JOB_MAX_ATTEMPTS
    other provider errors (bad_request, ...) -> failed, never retried
    unexpected exception                     -> logged with traceback, treated as retryable

Known gap: if the worker crashes after ZREM and before it saves the job's final
state, the job is lost (it stays "running" and is no longer in gw:queue). The
fix, a processing set with a lease plus a reaper that re-queues expired
leases, is in Part 8. A clean shutdown (SIGTERM/SIGINT) is safe: jobs still
running after the drain timeout are put back on the queue.

Metrics are served on :9101 (same gw_* names as the gateway, plus gw_worker_up).
"""

import asyncio
import logging
import signal
import sys
import time
from typing import Any

from prometheus_client import Gauge, start_http_server
from pydantic import ValidationError
from redis.exceptions import RedisError

# Imported for its side effect too: registers every gw_* metric in this process,
# so the worker's :9101 endpoint exposes the same metric names as the gateway.
from gateway import jobs, metrics
from gateway.config import (
    JOB_MAX_ATTEMPTS,
    REQUEST_CLASSES,
    WORKER_BATCH,
    WORKER_CONCURRENCY,
    WORKER_POLL_S,
)
from gateway.outcomes import FAILOVER_ON
from gateway.providers import ProviderError
from gateway.redis_client import close_redis, ping_redis
from gateway.router import AllProvidersDegraded, route
from gateway.schemas import ChatBody, Ctx
from gateway.usage import record_usage

log = logging.getLogger("gateway.worker")

METRICS_PORT = 9101
DRAIN_TIMEOUT_S = 30

worker_up = Gauge("gw_worker_up", "1 while the worker process is running")


def _log_attempt(job: dict[str, Any], attempt: int, outcome: str, delay: float | None) -> None:
    log.info(
        "job job_id=%s tenant=%s feature=%s attempt=%d outcome=%s delay=%s",
        job["id"], job["tenant"], job["feature"], attempt, outcome,
        f"{delay:.1f}s" if delay is not None else "-",
    )


async def _retry(job: dict[str, Any], error: str) -> tuple[str, float | None]:
    """Count a failed attempt. Re-queue with full-jitter backoff, or mark dead."""
    now = time.time()
    job["attempt"] += 1
    job["last_error"] = error
    if job["attempt"] >= JOB_MAX_ATTEMPTS:
        job.update(status=jobs.DEAD, error=f"gave up after {job['attempt']} attempts: {error}", finished_at=now)
        await jobs.save_job(job)
        return jobs.DEAD, None
    delay = jobs.compute_backoff(job["attempt"])
    job.update(status=jobs.RETRYING, next_run_at=now + delay)
    if await jobs.save_job(job):
        await jobs.enqueue(job["id"], now + delay)
    return jobs.RETRYING, delay


async def process(job_id: str) -> None:
    """Run one claimed job to a final or re-queued state. Never raises, except on cancel."""
    job = await jobs.load_job(job_id)
    if job is None:
        log.warning("job job_id=%s claimed but expired", job_id)
        return
    attempt = job["attempt"] + 1  # this attempt's number, for the log
    job.update(status=jobs.RUNNING, attempt_started_at=time.time())
    await jobs.save_job(job)

    outcome, delay = "error", None
    try:
        try:
            body = ChatBody(**job["body"])
        except ValidationError as exc:
            outcome = "invalid_body"
            job.update(status=jobs.FAILED, error=f"invalid body: {exc}", finished_at=time.time())
            return
        cls = REQUEST_CLASSES.get(body.model)  # type: ignore[call-overload]
        if cls is None:
            outcome = "unknown_request_class"
            job.update(status=jobs.FAILED, error=f"unknown request class {body.model!r}", finished_at=time.time())
            return
        ctx = Ctx(tenant=job["tenant"], feature=job["feature"],
                  request_id=job["request_id"], run_id=job.get("run_id"))

        try:
            result = await route(body.messages, body.passthrough_params(), cls, ctx)
        except AllProvidersDegraded as exc:
            status, delay = await _retry(job, str(exc))
            outcome = f"all_providers_degraded->{status}"
        except ProviderError as exc:
            if exc.outcome in FAILOVER_ON:
                status, delay = await _retry(job, f"{exc.provider}: {exc.outcome}")
                outcome = f"{exc.outcome}->{status}"
            else:
                outcome = f"{exc.outcome}->failed"
                job.update(status=jobs.FAILED, error=f"{exc.provider}: {exc.outcome}: {exc}", finished_at=time.time())
        else:
            outcome = "success"
            failover = result.provider != cls.deployments[0].provider
            job.update(
                status=jobs.DONE,
                result=result.resp.model_dump(),
                provider=result.provider,
                model=result.model,
                cost_usd=result.cost_usd,
                error=None,
                finished_at=time.time(),
            )
            await record_usage(ctx.tenant, ctx.run_id, result.cost_usd, source="job", failover=failover)

    except asyncio.CancelledError:
        # Shutting down mid-job: put it back without counting an attempt.
        outcome = "cancelled->queued"
        job.update(status=jobs.QUEUED, next_run_at=time.time())
        try:
            await asyncio.shield(_requeue_now(job))
        except Exception as exc:  # noqa: BLE001
            log.error("job job_id=%s lost on shutdown: %s", job_id, exc)
        raise
    except Exception as exc:  # noqa: BLE001 - a bug or Redis blip must not kill the worker
        log.exception("job job_id=%s crashed", job_id)
        try:
            status, delay = await _retry(job, f"worker error: {exc}")
            outcome = f"error->{status}"
        except Exception:  # noqa: BLE001
            log.exception("job job_id=%s could not be re-queued", job_id)
    finally:
        if job["status"] in (jobs.DONE, jobs.FAILED):
            try:
                await jobs.save_job(job)
            except Exception:  # noqa: BLE001
                log.exception("job job_id=%s final state not saved", job_id)
        _log_attempt(job, attempt, outcome, delay)


async def _requeue_now(job: dict[str, Any]) -> None:
    if await jobs.save_job(job):
        await jobs.enqueue(job["id"], job["next_run_at"])


async def poll_once(inflight: set[asyncio.Task]) -> int:
    """One poll: update the queue gauge, claim due jobs up to free capacity, start them.

    Returns the number of jobs started.
    """
    metrics.gw_queue_depth.set(await jobs.queue_depth())
    free = WORKER_CONCURRENCY - len(inflight)
    if free <= 0:
        return 0
    started = 0
    for job_id in await jobs.due(min(WORKER_BATCH, free)):
        if not await jobs.claim(job_id):
            continue  # another worker got it first
        task = asyncio.create_task(process(job_id), name=f"job:{job_id}")
        inflight.add(task)
        task.add_done_callback(inflight.discard)
        started += 1
    return started


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    start_http_server(METRICS_PORT)
    worker_up.set(1)
    log.info("worker started, redis=%s, concurrency=%d", await ping_redis(), WORKER_CONCURRENCY)

    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:
            pass  # Windows: Ctrl+C arrives as KeyboardInterrupt instead

    inflight: set[asyncio.Task] = set()
    try:
        while not stop.is_set():
            try:
                await poll_once(inflight)
            except (RedisError, OSError) as exc:
                log.warning("poll failed: %s", exc)
            try:
                await asyncio.wait_for(stop.wait(), timeout=WORKER_POLL_S)
            except asyncio.TimeoutError:
                pass
    finally:
        # Stop claiming; give running jobs up to DRAIN_TIMEOUT_S, then re-queue the rest.
        if inflight:
            log.info("draining %d running job(s)", len(inflight))
            _, still = await asyncio.wait(set(inflight), timeout=DRAIN_TIMEOUT_S)
            for task in still:
                task.cancel()
            await asyncio.gather(*still, return_exceptions=True)
        worker_up.set(0)
        await close_redis()
        log.info("worker stopped")


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        pass
    sys.exit(0)
