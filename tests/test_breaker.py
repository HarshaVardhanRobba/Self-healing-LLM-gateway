"""Circuit breaker transitions, with state in fakeredis (see conftest.py).

Time is controlled by monkeypatching time.time, probes by random.random.
Outcomes go through hooks.on_outcome, exactly as call_provider reports them.
"""

import time

import pytest
from fastapi.testclient import TestClient
from prometheus_client import REGISTRY

from gateway import breaker, config, hooks, main
from gateway.breaker import CLOSED, HALF_OPEN, OPEN, CircuitBreaker
from gateway.config import (
    COOLDOWN_S,
    MIN_REQUESTS,
    P95_BUDGET_MS,
    PROBE_RATIO,
    PROBES_TO_CLOSE,
)

P = "nvidia_nim"
T0 = 1_700_000_000.0


@pytest.fixture
def clock(monkeypatch):
    state = {"now": T0}
    monkeypatch.setattr(time, "time", lambda: state["now"])
    return state


@pytest.fixture
def cb(clock):
    return CircuitBreaker(P)


async def feed(outcome: str, n: int = 1, latency_ms: float = 100) -> None:
    for _ in range(n):
        await hooks.on_outcome(P, "smart", outcome, latency_ms)


def gauge() -> float | None:
    return REGISTRY.get_sample_value("gw_circuit_state", {"provider": P})


async def trip(clock) -> None:
    """Drive a fresh breaker to OPEN on error rate."""
    await feed("timeout", MIN_REQUESTS)
    assert await CircuitBreaker(P).state() == OPEN


# --- closed ----------------------------------------------------------------------


async def test_missing_hash_means_closed(cb):
    assert await cb.state() == CLOSED
    assert await cb.allow() is True
    assert gauge() == 0


async def test_stays_closed_below_min_requests_even_if_all_fail(cb):
    await feed("server_error", MIN_REQUESTS - 1)
    assert await cb.state() == CLOSED


async def test_opens_on_error_rate(cb, caplog):
    before = REGISTRY.get_sample_value("gw_breaker_transitions_total", {"provider": P, "to_state": OPEN}) or 0
    await feed("success", 4)
    await feed("timeout", 6)  # 10 calls, 60% counted failures
    assert await cb.state() == OPEN
    assert await cb.allow() is False
    assert gauge() == 2
    assert REGISTRY.get_sample_value("gw_breaker_transitions_total", {"provider": P, "to_state": OPEN}) == before + 1
    assert f"[breaker] {P} CLOSED -> OPEN: error rate 60% (10 calls)" in caplog.text


async def test_stays_closed_just_below_error_threshold(cb):
    await feed("success", 6)
    await feed("timeout", 4)  # 40%
    assert await cb.state() == CLOSED


async def test_opens_on_p95_over_budget_without_errors(cb, caplog):
    await feed("success", MIN_REQUESTS, latency_ms=P95_BUDGET_MS + 1000)
    assert await cb.state() == OPEN
    assert "p95" in caplog.text and "budget" in caplog.text


async def test_caller_side_outcomes_never_open_it(cb):
    await feed("content_filter", 10)
    await feed("bad_request", 10)
    await feed("context_window", 10)
    assert await cb.state() == CLOSED


# --- open -> half_open -----------------------------------------------------------


async def test_open_blocks_until_cooldown_then_half_open(cb, clock):
    await trip(clock)
    clock["now"] += COOLDOWN_S - 1
    assert await cb.allow() is False
    assert (await cb.describe())["seconds_until_half_open"] == 1.0
    clock["now"] += 1
    assert await cb.state() == HALF_OPEN
    assert gauge() == 1


async def test_outcomes_while_open_are_ignored(cb, clock):
    await trip(clock)
    await feed("success", 20)
    assert await cb.state() == OPEN


# --- half_open -------------------------------------------------------------------


async def half_open(cb, clock) -> None:
    await trip(clock)
    clock["now"] += COOLDOWN_S
    assert await cb.state() == HALF_OPEN


async def test_half_open_allow_follows_probe_ratio(cb, clock, monkeypatch):
    await half_open(cb, clock)
    monkeypatch.setattr(breaker.random, "random", lambda: PROBE_RATIO - 0.01)
    assert await cb.allow() is True
    monkeypatch.setattr(breaker.random, "random", lambda: PROBE_RATIO)
    assert await cb.allow() is False
    monkeypatch.setattr(breaker.random, "random", lambda: 0.99)
    assert await cb.allow() is False


async def test_half_open_closes_after_enough_probe_successes(cb, clock):
    await half_open(cb, clock)
    await feed("success", PROBES_TO_CLOSE - 1)
    assert await cb.state() == HALF_OPEN
    assert (await cb.describe())["probe_ok"] == PROBES_TO_CLOSE - 1
    await feed("success")
    assert await cb.state() == CLOSED
    assert gauge() == 0
    assert (await cb.describe())["closed_at"] == clock["now"]


async def test_half_open_reopens_on_one_failure_and_restarts_cooldown(cb, clock):
    await half_open(cb, clock)
    await feed("success")
    clock["now"] += 5
    await feed("rate_limit")
    assert await cb.state() == OPEN
    info = await cb.describe()
    assert info["opened_at"] == clock["now"]
    assert info["probe_ok"] == 0
    assert info["seconds_until_half_open"] == COOLDOWN_S
    clock["now"] += COOLDOWN_S - 1
    assert await cb.state() == OPEN
    clock["now"] += 1
    assert await cb.state() == HALF_OPEN


async def test_caller_side_outcome_counts_as_probe_success(cb, clock):
    await half_open(cb, clock)
    await feed("content_filter", PROBES_TO_CLOSE)
    assert await cb.state() == CLOSED


# --- after closing -------------------------------------------------------------------


async def test_old_failures_before_closed_at_do_not_retrip(cb, clock):
    await half_open(cb, clock)
    clock["now"] += 1
    await feed("success", PROBES_TO_CLOSE)
    assert await cb.state() == CLOSED
    # The 10 timeouts that tripped it are still inside the 60 s health window,
    # but only calls since closed_at count. One more failure must not re-open it.
    clock["now"] += 1
    await feed("timeout")
    assert await cb.state() == CLOSED


async def test_state_survives_restart(cb, clock):
    await trip(clock)
    breaker._breakers.clear()  # simulate a fresh process
    fresh = breaker.get_breaker(P)
    assert fresh is not cb
    assert await fresh.state() == OPEN
    assert await fresh.allow() is False


# --- robustness and admin -----------------------------------------------------------


async def test_redis_errors_treat_breaker_as_closed(monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    class Broken:
        async def hgetall(self, *a, **kw):
            raise RedisConnectionError("down")

    monkeypatch.setattr(breaker, "r", Broken())
    cb = CircuitBreaker(P)
    assert await cb.allow() is True
    await cb.on_result("timeout")  # must not raise


def test_get_breaker_is_cached():
    assert breaker.get_breaker("openai") is breaker.get_breaker("openai")


@pytest.fixture
def admin(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_KEY", "secret")
    return TestClient(main.app)


def test_admin_requires_key(admin):
    assert admin.get("/admin/breakers").status_code == 403
    assert admin.get("/admin/breakers", headers={"X-Admin-Key": "nope"}).status_code == 403
    assert admin.post(f"/admin/breakers/{P}/reset").status_code == 403


def test_admin_disabled_when_key_unset(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_KEY", "")
    client = TestClient(main.app)
    assert client.get("/admin/breakers", headers={"X-Admin-Key": ""}).status_code == 403


async def test_admin_list_and_reset(admin, clock):
    await trip(clock)
    h = {"X-Admin-Key": "secret"}

    body = admin.get("/admin/breakers", headers=h).json()
    assert set(body) == set(config.PROVIDERS)
    assert body[P]["state"] == OPEN
    assert body[P]["seconds_until_half_open"] == COOLDOWN_S
    assert body["openai"]["state"] == CLOSED

    clock["now"] += 1
    reset = admin.post(f"/admin/breakers/{P}/reset", headers=h).json()
    assert reset["state"] == CLOSED
    assert await CircuitBreaker(P).state() == CLOSED
    # Reset sets closed_at, so the old failures don't re-trip it.
    await feed("timeout")
    assert await CircuitBreaker(P).state() == CLOSED

    assert admin.post("/admin/breakers/nope/reset", headers=h).status_code == 404
