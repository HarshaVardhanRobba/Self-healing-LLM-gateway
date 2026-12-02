"""Hedged requests (router.hedged_call and route() for classes with hedge_after_ms).

call_provider is replaced by a fake that sleeps per provider. Times are scaled
down 10x from production (hedge at 150 ms instead of 1500 ms) to keep the
suite fast.
"""

import asyncio
import dataclasses
import time

import pytest
from prometheus_client import REGISTRY

from gateway import config, hooks, providers
from gateway.config import REQUEST_CLASSES
from gateway.main import Ctx
from gateway.providers import CallResult, ProviderError
from gateway.router import AllProvidersDegraded, hedged_call, route

HEDGE_MS = 150
FAST = dataclasses.replace(REQUEST_CLASSES["fast"], hedge_after_ms=HEDGE_MS)
SMART = REQUEST_CLASSES["smart"]
PRIMARY, BACKUP, THIRD = FAST.deployments
CTX = Ctx(tenant="t", feature="f", request_id="r")
MSGS = [{"role": "user", "content": "hi"}]


def metric(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture
def fake(monkeypatch):
    """script[provider] = (seconds, outcome). Records calls, cancellations, failovers."""
    state = {"script": {}, "calls": [], "cancelled": [], "finished": [], "failovers": []}

    async def fake_call_provider(dep, messages, params, cls, ctx):
        state["calls"].append(dep.provider)
        delay, outcome = state["script"].get(dep.provider, (0.0, "success"))
        try:
            await asyncio.sleep(delay)
        except asyncio.CancelledError:
            state["cancelled"].append(dep.provider)
            raise
        state["finished"].append(dep.provider)
        if outcome != "success":
            raise ProviderError(dep.provider, outcome)
        return CallResult(resp=None, provider=dep.provider, model=dep.model,
                          cost_usd=0.0, latency_ms=delay * 1000, input_tokens=1, output_tokens=1)

    monkeypatch.setattr(providers, "call_provider", fake_call_provider)
    monkeypatch.setattr(hooks, "on_failover", lambda f, t, c: state["failovers"].append((f, t, c)))
    monkeypatch.setattr(config, "FAILOVER_ENABLED", True)
    return state


def no_pending_tasks() -> bool:
    return asyncio.all_tasks() == {asyncio.current_task()}


async def timed(coro):
    t0 = time.perf_counter()
    result = await coro
    return result, time.perf_counter() - t0


# --- hedged_call ------------------------------------------------------------------


async def test_primary_fast_wins_backup_never_called(fake):
    fake["script"][PRIMARY.provider] = (0.01, "success")
    wins = metric("gw_hedge_wins_total", provider=PRIMARY.provider, role="no_hedge")
    hedges = metric("gw_hedges_total", request_class="fast")

    result = await hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX)

    assert result.provider == PRIMARY.provider
    assert fake["calls"] == [PRIMARY.provider]
    assert metric("gw_hedge_wins_total", provider=PRIMARY.provider, role="no_hedge") == wins + 1
    assert metric("gw_hedges_total", request_class="fast") == hedges
    assert no_pending_tasks()


async def test_slow_primary_hedge_wins_and_primary_cancelled(fake, caplog):
    caplog.set_level("INFO")
    fake["script"][PRIMARY.provider] = (0.5, "success")
    fake["script"][BACKUP.provider] = (0.02, "success")
    wins = metric("gw_hedge_wins_total", provider=BACKUP.provider, role="hedge")
    hedges = metric("gw_hedges_total", request_class="fast")

    result, elapsed = await timed(hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX))

    assert result.provider == BACKUP.provider
    assert fake["cancelled"] == [PRIMARY.provider]
    assert PRIMARY.provider not in fake["finished"]
    assert 0.15 <= elapsed < 0.3  # ~ hedge_after (0.15) + backup (0.02), not primary's 0.5
    assert metric("gw_hedge_wins_total", provider=BACKUP.provider, role="hedge") == wins + 1
    assert metric("gw_hedges_total", request_class="fast") == hedges + 1
    assert "hedge fired class=fast" in caplog.text
    assert no_pending_tasks()


async def test_slow_primary_still_wins_race_if_it_finishes_first(fake):
    fake["script"][PRIMARY.provider] = (0.2, "success")
    fake["script"][BACKUP.provider] = (0.5, "success")
    wins = metric("gw_hedge_wins_total", provider=PRIMARY.provider, role="primary")

    result = await hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX)

    assert result.provider == PRIMARY.provider
    assert fake["cancelled"] == [BACKUP.provider]
    assert metric("gw_hedge_wins_total", provider=PRIMARY.provider, role="primary") == wins + 1
    assert no_pending_tasks()


async def test_primary_fails_fast_backup_called_immediately_no_hedge(fake):
    fake["script"][PRIMARY.provider] = (0.01, "server_error")
    fake["script"][BACKUP.provider] = (0.01, "success")
    hedges = metric("gw_hedges_total", request_class="fast")

    result, elapsed = await timed(hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX))

    assert result.provider == BACKUP.provider
    assert fake["calls"] == [PRIMARY.provider, BACKUP.provider]
    assert elapsed < 0.1  # didn't wait for hedge_after_ms
    assert metric("gw_hedges_total", request_class="fast") == hedges
    assert no_pending_tasks()


async def test_primary_bad_request_raised_backup_never_called(fake):
    fake["script"][PRIMARY.provider] = (0.01, "bad_request")
    with pytest.raises(ProviderError) as info:
        await hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX)
    assert info.value.outcome == "bad_request"
    assert fake["calls"] == [PRIMARY.provider]
    assert no_pending_tasks()


async def test_both_slow_both_fail_raises_last_error(fake):
    fake["script"][PRIMARY.provider] = (0.2, "timeout")
    fake["script"][BACKUP.provider] = (0.3, "server_error")  # finishes last
    with pytest.raises(ProviderError) as info:
        await hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX)
    assert info.value.provider == BACKUP.provider
    assert info.value.outcome == "server_error"
    assert [(e.provider, e.outcome) for e in info.value.hedge_errors] == [
        (PRIMARY.provider, "timeout"),
        (BACKUP.provider, "server_error"),
    ]
    assert fake["cancelled"] == []
    assert no_pending_tasks()


async def test_hedge_fails_primary_still_wins(fake):
    fake["script"][PRIMARY.provider] = (0.3, "success")
    fake["script"][BACKUP.provider] = (0.01, "rate_limit")
    result = await hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX)
    assert result.provider == PRIMARY.provider
    assert fake["cancelled"] == []


async def test_outer_cancellation_cancels_both_calls(fake):
    fake["script"][PRIMARY.provider] = (5, "success")
    fake["script"][BACKUP.provider] = (5, "success")
    task = asyncio.create_task(hedged_call(PRIMARY, BACKUP, MSGS, {}, FAST, CTX))
    await asyncio.sleep(0.2)  # hedge has fired
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert sorted(fake["cancelled"]) == sorted([PRIMARY.provider, BACKUP.provider])
    assert no_pending_tasks()


# --- route() ------------------------------------------------------------------------


async def test_route_hedges_fast_class(fake):
    fake["script"][PRIMARY.provider] = (0.5, "success")
    fake["script"][BACKUP.provider] = (0.02, "success")
    result = await route(MSGS, {}, FAST, CTX)
    assert result.provider == BACKUP.provider
    assert fake["failovers"] == [(PRIMARY.provider, BACKUP.provider, "fast")]


async def test_route_moves_past_both_after_hedge_fails(fake):
    fake["script"][PRIMARY.provider] = (0.2, "timeout")
    fake["script"][BACKUP.provider] = (0.2, "server_error")
    result = await route(MSGS, {}, FAST, CTX)
    assert result.provider == THIRD.provider
    assert fake["calls"] == [PRIMARY.provider, BACKUP.provider, THIRD.provider]


async def test_route_all_fail_reports_every_provider(fake):
    fake["script"][PRIMARY.provider] = (0.2, "timeout")
    fake["script"][BACKUP.provider] = (0.2, "server_error")
    fake["script"][THIRD.provider] = (0.01, "rate_limit")
    with pytest.raises(AllProvidersDegraded) as info:
        await route(MSGS, {}, FAST, CTX)
    assert info.value.reasons == {
        PRIMARY.provider: "failed: timeout",
        BACKUP.provider: "failed: server_error",
        THIRD.provider: "failed: rate_limit",
    }


async def test_smart_never_hedges(fake):
    assert SMART.hedge_after_ms is None
    first = SMART.deployments[0].provider
    fake["script"][first] = (0.3, "success")
    hedges = metric("gw_hedges_total", request_class="smart")
    result = await route(MSGS, {}, SMART, CTX)
    assert result.provider == first
    assert fake["calls"] == [first]
    assert metric("gw_hedges_total", request_class="smart") == hedges


def test_fast_class_is_configured_to_hedge():
    assert REQUEST_CLASSES["fast"].hedge_after_ms == 1500
    assert REQUEST_CLASSES["bulk"].hedge_after_ms is None
