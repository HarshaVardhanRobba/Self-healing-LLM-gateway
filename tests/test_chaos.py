"""Fault injection: maybe_inject, its effect on call_provider, and the /admin/chaos endpoints.

Redis is fakeredis (conftest).
"""

import asyncio
import logging
import time
import typing
from dataclasses import replace

import pytest
from fastapi.testclient import TestClient

from gateway import chaos, main, redis_client
from gateway.config import PROVIDERS, REQUEST_CLASSES
from gateway.providers import ProviderError, call_provider, classify
from gateway.schemas import Ctx

P = PROVIDERS[0]
ADMIN = {"X-Admin-Key": "secret"}


async def set_raw(provider: str, **fields) -> None:
    await redis_client.r.hset(chaos.chaos_key(provider), mapping=fields)


# --- maybe_inject -------------------------------------------------------------------


@pytest.mark.parametrize("error_type", chaos.ERROR_TYPES)
async def test_error_rate_one_always_raises_with_outcome(error_type):
    await set_raw(P, error_rate=1.0, latency_ms=0, error_type=error_type)
    for _ in range(20):
        with pytest.raises(chaos.ChaosError) as info:
            await chaos.maybe_inject(P)
        assert info.value.outcome == error_type
        assert classify(info.value) == error_type


async def test_latency_only_sleeps_without_error():
    await set_raw(P, error_rate=0, latency_ms=200, error_type="server_error")
    t0 = time.perf_counter()
    await chaos.maybe_inject(P)
    elapsed = time.perf_counter() - t0
    assert 0.18 <= elapsed < 0.5


async def test_error_rate_follows_random(monkeypatch):
    await set_raw(P, error_rate=0.5, latency_ms=0, error_type="rate_limit")
    monkeypatch.setattr(chaos.random, "random", lambda: 0.49)
    with pytest.raises(chaos.ChaosError):
        await chaos.maybe_inject(P)
    monkeypatch.setattr(chaos.random, "random", lambda: 0.5)
    await chaos.maybe_inject(P)  # no error


async def test_expired_settings_are_cleared_and_not_injected():
    await set_raw(P, error_rate=1.0, latency_ms=5000, error_type="server_error", expires_at=time.time() - 1)
    t0 = time.perf_counter()
    await chaos.maybe_inject(P)  # no sleep, no error
    assert time.perf_counter() - t0 < 0.1
    assert await redis_client.r.exists(chaos.chaos_key(P)) == 0


async def test_nothing_set_returns_immediately():
    await chaos.maybe_inject(P)
    assert await chaos.get_chaos(P) is None


async def test_redis_error_never_breaks_the_call(monkeypatch, caplog):
    from redis.exceptions import ConnectionError as RedisConnectionError

    class Broken:
        async def hgetall(self, *a, **kw):
            raise RedisConnectionError("down")

    monkeypatch.setattr(redis_client, "r", Broken())
    await chaos.maybe_inject(P)  # must not raise
    assert "settings unavailable" in caplog.text


# --- through call_provider ------------------------------------------------------------


@pytest.fixture
def no_hooks(monkeypatch):
    from gateway import hooks

    async def on_outcome(*a, **kw):
        return None

    monkeypatch.setattr(hooks, "on_outcome", on_outcome)


async def test_injected_error_becomes_provider_error(no_hooks, monkeypatch):
    import litellm

    async def never_called(**kw):
        raise AssertionError("provider must not be called")

    monkeypatch.setattr(litellm, "acompletion", never_called)
    cls = REQUEST_CLASSES["smart"]
    dep = cls.deployments[0]
    await chaos.set_chaos(dep.provider, 1.0, 0, "server_error")
    with pytest.raises(ProviderError) as info:
        await call_provider(dep, [{"role": "user", "content": "hi"}], {}, cls, Ctx("t", "f", "r"))
    assert (info.value.provider, info.value.outcome) == (dep.provider, "server_error")


async def test_latency_above_class_timeout_is_a_real_timeout(no_hooks, monkeypatch):
    import litellm

    async def never_called(**kw):
        raise AssertionError("provider must not be called")

    monkeypatch.setattr(litellm, "acompletion", never_called)
    cls = replace(REQUEST_CLASSES["smart"], timeout_s=0.1)
    dep = cls.deployments[0]
    await chaos.set_chaos(dep.provider, 0.0, 2000, "server_error")
    t0 = time.perf_counter()
    with pytest.raises(ProviderError) as info:
        await call_provider(dep, [{"role": "user", "content": "hi"}], {}, cls, Ctx("t", "f", "r"))
    assert info.value.outcome == "timeout"
    assert time.perf_counter() - t0 < 0.5  # cut off at timeout_s, not after the full 2 s


# --- admin endpoints ---------------------------------------------------------------------


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setattr(main, "ADMIN_KEY", "secret")
    return TestClient(main.app)


@pytest.mark.parametrize("headers", [{}, {"X-Admin-Key": "wrong"}])
def test_admin_requires_key(client, headers):
    assert client.get("/admin/chaos", headers=headers).status_code == 403
    assert client.post(f"/admin/chaos/{P}", json={"error_rate": 1.0}, headers=headers).status_code == 403
    assert client.delete(f"/admin/chaos/{P}", headers=headers).status_code == 403


def test_missing_key_with_invalid_body_is_still_403(client):
    assert client.post(f"/admin/chaos/{P}", json={"error_rate": 7}).status_code == 403


@pytest.mark.parametrize("body", [
    {"error_rate": 1.5},
    {"error_rate": -0.1},
    {"error_rate": 1.0, "latency_ms": -1},
    {"error_rate": 1.0, "latency_ms": 120_001},
    {"error_rate": 1.0, "error_type": "bogus"},
    {"error_rate": 1.0, "duration_s": 0},
    {"error_rate": 1.0, "typo_field": 1},
    {"latency_ms": 100},  # error_rate is required
])
async def test_invalid_bodies_rejected(client, body):
    resp = client.post(f"/admin/chaos/{P}", json=body, headers=ADMIN)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "invalid_request"
    assert await chaos.get_chaos(P) is None


def test_unknown_provider_404(client):
    assert client.post("/admin/chaos/nope", json={"error_rate": 1.0}, headers=ADMIN).status_code == 404
    assert client.delete("/admin/chaos/nope", headers=ADMIN).status_code == 404


async def test_set_get_clear_round_trip_and_log(client, caplog):
    caplog.set_level(logging.WARNING)
    resp = client.post(f"/admin/chaos/{P}", headers=ADMIN,
                       json={"error_rate": 1.0, "error_type": "server_error", "duration_s": 180})
    assert resp.status_code == 200
    body = resp.json()["chaos"]
    assert (body["error_rate"], body["latency_ms"], body["error_type"]) == (1.0, 0, "server_error")
    assert 179 <= body["seconds_remaining"] <= 180
    assert f"[chaos] {P}: error_rate=1.0 server_error for 180s" in caplog.text
    assert 180 <= await redis_client.r.ttl(chaos.chaos_key(P)) <= 240  # Redis drops it soon after

    status = client.get("/admin/chaos", headers=ADMIN).json()
    assert set(status) == set(PROVIDERS)
    assert status[P]["error_type"] == "server_error"
    assert all(status[p] is None for p in PROVIDERS if p != P)

    assert client.delete(f"/admin/chaos/{P}", headers=ADMIN).json() == {"provider": P, "chaos": None, "was_active": True}
    assert f"[chaos] {P}: cleared" in caplog.text
    assert client.get("/admin/chaos", headers=ADMIN).json()[P] is None


async def test_latency_only_until_cleared(client, caplog):
    caplog.set_level(logging.WARNING)
    client.post(f"/admin/chaos/{P}", headers=ADMIN, json={"error_rate": 0, "latency_ms": 12000})
    assert f"[chaos] {P}: error_rate=0.0 server_error latency_ms=12000 until cleared" in caplog.text
    assert await redis_client.r.ttl(chaos.chaos_key(P)) == -1  # no expiry


def test_body_error_types_match_chaos_module():
    allowed = typing.get_args(main.ChaosBody.model_fields["error_type"].annotation)
    assert set(allowed) == set(chaos.ERROR_TYPES)
