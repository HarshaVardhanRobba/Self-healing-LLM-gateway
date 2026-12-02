"""Worker: claim, process, retry with backoff, dead, caller errors, concurrency, gauge.

route() is faked; Redis is fakeredis (conftest).
"""

import asyncio
import time

import litellm
import pytest
from prometheus_client import REGISTRY

from gateway import jobs, redis_client, worker
from gateway.config import JOB_MAX_ATTEMPTS, WORKER_CONCURRENCY
from gateway.providers import CallResult, ProviderError
from gateway.router import AllProvidersDegraded
from gateway.schemas import Ctx

BODY = {"model": "bulk", "messages": [{"role": "user", "content": "hi"}]}
T0 = 1_700_000_000.0


@pytest.fixture
def clock(monkeypatch):
    state = {"now": T0}
    monkeypatch.setattr(time, "time", lambda: state["now"])
    return state


@pytest.fixture
def fake_route(monkeypatch):
    s = {"raise": None, "calls": [], "delay": 0.0, "provider": "gemini"}

    async def route(messages, params, cls, ctx):
        s["calls"].append((cls.name, ctx, params))
        if s["delay"]:
            await asyncio.sleep(s["delay"])
        if s["raise"]:
            raise s["raise"]
        resp = litellm.ModelResponse(
            model="m", choices=[{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        )
        return CallResult(resp=resp, provider=s["provider"], model=f"{s['provider']}/m", cost_usd=0.002,
                          latency_ms=10, input_tokens=1, output_tokens=1)

    monkeypatch.setattr(worker, "route", route)
    return s


async def submit(key: str = "k1", run_id: str | None = "run-1", body: dict = BODY) -> str:
    ctx = Ctx(tenant="tenant-a", feature="feat", request_id="req-1", run_id=run_id)
    _, job_id, _ = await jobs.submit(ctx, body, key)
    return job_id


async def claim_and_process(job_id: str) -> dict:
    assert await jobs.claim(job_id)
    await worker.process(job_id)
    return await jobs.load_job(job_id)


# --- outcomes -------------------------------------------------------------------------------


async def test_queued_job_done_and_removed_from_queue(clock, fake_route, caplog):
    caplog.set_level("INFO")
    job_id = await submit(body={**BODY, "max_tokens": 7})
    job = await claim_and_process(job_id)
    assert job["status"] == "done"
    assert job["provider"] == "gemini" and job["model"] == "gemini/m"
    assert job["cost_usd"] == pytest.approx(0.002)
    assert job["result"]["choices"][0]["message"]["content"] == "ok"
    assert job["attempt_started_at"] == T0 and job["finished_at"] == T0
    assert await redis_client.r.zscore(jobs.QUEUE_KEY, job_id) is None

    cls_name, ctx, params = fake_route["calls"][0]
    assert cls_name == "bulk"
    assert (ctx.tenant, ctx.feature, ctx.request_id, ctx.run_id) == ("tenant-a", "feat", "req-1", "run-1")
    assert params == {"max_tokens": 7}
    assert f"job_id={job_id} tenant=tenant-a feature=feat attempt=1 outcome=success delay=-" in caplog.text


@pytest.mark.parametrize("error,label", [
    (AllProvidersDegraded("bulk"), "all_providers_degraded"),
    (ProviderError("gemini", "timeout"), "timeout"),
    (ProviderError("gemini", "content_filter"), "content_filter"),
])
async def test_retryable_failure_retrying_in_future(clock, fake_route, monkeypatch, caplog, error, label):
    caplog.set_level("INFO")
    monkeypatch.setattr(jobs.random, "uniform", lambda lo, hi: hi)  # worst-case delay
    fake_route["raise"] = error
    job_id = await submit()
    job = await claim_and_process(job_id)
    assert job["status"] == "retrying"
    assert job["attempt"] == 1
    assert job["last_error"]
    # attempt 1: random(0, min(300, 2 * 2^1)) -> at most 4 s
    assert job["next_run_at"] == pytest.approx(T0 + 4)
    assert await redis_client.r.zscore(jobs.QUEUE_KEY, job_id) == pytest.approx(T0 + 4)
    assert f"attempt=1 outcome={label}->retrying delay=4.0s" in caplog.text


async def test_dead_after_max_attempts(clock, fake_route):
    fake_route["raise"] = AllProvidersDegraded("bulk")
    job_id = await submit()
    for attempt in range(1, JOB_MAX_ATTEMPTS + 1):
        job = await claim_and_process(job_id)
        assert job["attempt"] == attempt
        if attempt < JOB_MAX_ATTEMPTS:
            assert job["status"] == "retrying"
            clock["now"] = job["next_run_at"]  # jump to the due time
            assert await jobs.due(10) == [job_id]
    assert job["status"] == "dead"
    assert "gave up after 8 attempts" in job["error"]
    assert await redis_client.r.zscore(jobs.QUEUE_KEY, job_id) is None
    assert len(fake_route["calls"]) == JOB_MAX_ATTEMPTS


@pytest.mark.parametrize("outcome", ["bad_request", "context_window"])
async def test_caller_error_fails_immediately(clock, fake_route, outcome):
    fake_route["raise"] = ProviderError("gemini", outcome)
    job_id = await submit()
    job = await claim_and_process(job_id)
    assert job["status"] == "failed"
    assert job["attempt"] == 0
    assert outcome in job["error"]
    assert await redis_client.r.zcard(jobs.QUEUE_KEY) == 0


async def test_unexpected_exception_is_retryable(clock, fake_route):
    fake_route["raise"] = RuntimeError("boom")
    job_id = await submit()
    job = await claim_and_process(job_id)
    assert job["status"] == "retrying"
    assert "boom" in job["last_error"]


async def test_expired_job_is_skipped(clock, fake_route):
    job_id = await submit()
    await redis_client.r.delete(jobs.job_key(job_id))
    assert await jobs.claim(job_id)
    await worker.process(job_id)  # must not raise
    assert fake_route["calls"] == []


async def test_job_usage_recorded_with_failover(clock, fake_route):
    fake_route["provider"] = "openai"  # bulk's first choice is gemini
    await claim_and_process(await submit())
    data = await redis_client.r.hgetall("gw:usage:tenant-a:run-1")
    assert data["job_calls"] == "1" and data["failovers"] == "1" and data["calls"] == "1"


# --- claiming and polling ------------------------------------------------------------------


async def test_two_workers_one_job_runs_once(clock, fake_route):
    job_id = await submit()
    a, b = set(), set()
    started = await asyncio.gather(worker.poll_once(a), worker.poll_once(b))
    assert sorted(started) == [0, 1]
    await asyncio.gather(*a, *b)
    assert len(fake_route["calls"]) == 1
    assert (await jobs.load_job(job_id))["status"] == "done"


async def test_poll_takes_only_due_jobs(clock, fake_route):
    due_id = await submit("a")
    later_id = await submit("b")
    await jobs.enqueue(later_id, T0 + 60)
    inflight: set[asyncio.Task] = set()
    assert await worker.poll_once(inflight) == 1
    await asyncio.gather(*inflight)
    assert (await jobs.load_job(due_id))["status"] == "done"
    assert (await jobs.load_job(later_id))["status"] == "queued"


async def test_poll_caps_concurrency(clock, fake_route):
    fake_route["delay"] = 0.2
    for i in range(WORKER_CONCURRENCY + 5):
        await submit(f"k{i}")
    inflight: set[asyncio.Task] = set()
    assert await worker.poll_once(inflight) == WORKER_CONCURRENCY
    assert await worker.poll_once(inflight) == 0  # full: claims nothing more
    assert await redis_client.r.zcard(jobs.QUEUE_KEY) == 5  # unclaimed jobs stay queued
    await asyncio.gather(*inflight)
    assert await worker.poll_once(inflight) == 5
    await asyncio.gather(*inflight)


async def test_poll_updates_queue_depth_gauge(clock, fake_route):
    for i in range(3):
        await submit(f"g{i}")
    await jobs.enqueue("job_future", T0 + 999)
    await worker.poll_once(set())
    assert REGISTRY.get_sample_value("gw_queue_depth") == 4  # measured before claiming


async def test_cancelled_job_requeued_without_counting_attempt(clock, fake_route):
    fake_route["delay"] = 5
    job_id = await submit()
    assert await jobs.claim(job_id)
    task = asyncio.create_task(worker.process(job_id))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    job = await jobs.load_job(job_id)
    assert job["status"] == "queued"
    assert job["attempt"] == 0
    assert await redis_client.r.zscore(jobs.QUEUE_KEY, job_id) == T0
