"""Idempotency-Key on POST /v1/chat/completions. route() is faked; Redis is fakeredis (conftest)."""

import asyncio

import httpx
import litellm
import pytest
from fastapi.testclient import TestClient

from gateway import hooks, idempotency, main, redis_client
from gateway.config import REQUEST_CLASSES
from gateway.providers import CallResult, ProviderError
from gateway.router import AllProvidersDegraded

KEY, OTHER_KEY = "test-key", "other-key"
CHAT = {"model": "fast", "messages": [{"role": "user", "content": "hi"}]}


def headers(key: str = KEY, idem: str | None = "idem-1") -> dict[str, str]:
    h = {"Authorization": f"Bearer {key}", "X-Feature": "test", "X-Request-Id": "req-1"}
    if idem is not None:
        h["Idempotency-Key"] = idem
    return h


@pytest.fixture
def s(monkeypatch):
    """Scriptable fake route(): counts calls, can raise, can block on an Event."""
    state = {"calls": 0, "raise": None, "gate": None, "entered": asyncio.Event(), "client_results": []}

    async def fake_route(messages, params, cls, ctx):
        state["calls"] += 1
        state["entered"].set()
        if state["gate"] is not None:
            await state["gate"].wait()
        if state["raise"]:
            raise state["raise"]
        resp = litellm.ModelResponse(
            model="m", choices=[{"index": 0, "finish_reason": "stop",
                                 "message": {"role": "assistant", "content": f"answer {state['calls']}"}}],
        )
        return CallResult(resp=resp, provider="nvidia_nim", model="nvidia_nim/m", cost_usd=0.001,
                          latency_ms=5, input_tokens=1, output_tokens=1)

    monkeypatch.setattr(main, "API_KEYS", {KEY: "tenant-a", OTHER_KEY: "tenant-b"})
    monkeypatch.setattr(main, "route", fake_route)
    monkeypatch.setattr(hooks, "on_client_result", lambda c, st: state["client_results"].append(st))
    return state


@pytest.fixture
def client(s):
    return TestClient(main.app)


def post(client, body=CHAT, **kw):
    return client.post("/v1/chat/completions", json=body, headers=headers(**kw))


def test_same_key_twice_replays_and_routes_once(client, s):
    first = post(client)
    second = post(client)
    assert first.status_code == second.status_code == 200
    assert second.json() == first.json()
    assert second.headers["X-Idempotent-Replay"] == "true"
    assert "X-Idempotent-Replay" not in first.headers
    assert second.headers["X-Gateway-Provider"] == "nvidia_nim"
    assert s["calls"] == 1
    assert s["client_results"] == [200, 200]  # the replay is counted too


async def test_same_key_while_first_running_409(s):
    s["gate"] = asyncio.Event()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        first = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT, headers=headers()))
        await asyncio.wait_for(s["entered"].wait(), timeout=5)  # first request is inside route()

        second = await client.post("/v1/chat/completions", json=CHAT, headers=headers())
        assert second.status_code == 409
        assert second.json()["error"]["code"] == "idempotency_in_progress"
        assert second.headers["Retry-After"] == "2"

        s["gate"].set()
        assert (await first).status_code == 200
    assert s["calls"] == 1


def test_same_key_different_body_422(client, s):
    post(client)
    other = {**CHAT, "messages": [{"role": "user", "content": "something else"}]}
    resp = post(client, body=other)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "idempotency_key_reused"
    assert s["calls"] == 1


async def test_different_body_while_pending_is_also_422(client, s):
    pending_hash = idempotency.body_hash({"model": "fast", "messages": [{"role": "user", "content": "x"}]})
    assert await idempotency.begin("tenant-a", "idem-1", pending_hash, 60) is None
    assert post(client).status_code == 422


@pytest.mark.parametrize("error,status", [
    (AllProvidersDegraded("fast"), 503),
    (ProviderError("nvidia_nim", "server_error"), 502),
    (ProviderError("nvidia_nim", "bad_request"), 400),
])
async def test_failure_releases_key_and_retry_succeeds(client, s, error, status):
    s["raise"] = error
    assert post(client).status_code == status
    assert await redis_client.r.get("gw:idem:tenant-a:idem-1") is None
    s["raise"] = None
    retry = post(client)
    assert retry.status_code == 200
    assert "X-Idempotent-Replay" not in retry.headers
    assert s["calls"] == 2


def test_no_header_behaviour_unchanged(client, s):
    a, b = post(client, idem=None), post(client, idem=None)
    assert a.status_code == b.status_code == 200
    assert a.json() != b.json()
    assert "X-Idempotent-Replay" not in b.headers
    assert s["calls"] == 2


def test_keys_are_tenant_scoped(client, s):
    post(client, key=KEY)
    other = post(client, key=OTHER_KEY)
    assert "X-Idempotent-Replay" not in other.headers
    assert s["calls"] == 2


async def test_pending_ttl_is_class_timeout_x3_and_done_ttl_24h(s):
    seen = {}
    s["gate"] = asyncio.Event()
    transport = httpx.ASGITransport(app=main.app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
        task = asyncio.create_task(client.post("/v1/chat/completions", json=CHAT, headers=headers()))
        await asyncio.wait_for(s["entered"].wait(), timeout=5)
        seen["pending"] = await redis_client.r.ttl("gw:idem:tenant-a:idem-1")
        s["gate"].set()
        await task
    seen["done"] = await redis_client.r.ttl("gw:idem:tenant-a:idem-1")
    expected_pending = int(REQUEST_CLASSES["fast"].timeout_s * 3)
    assert expected_pending - 2 <= seen["pending"] <= expected_pending
    assert idempotency.DONE_TTL_S - 5 <= seen["done"] <= idempotency.DONE_TTL_S


def test_runs_without_idempotency_when_redis_is_down(client, s, monkeypatch):
    from redis.exceptions import ConnectionError as RedisConnectionError

    async def broken(*a, **kw):
        raise RedisConnectionError("down")

    monkeypatch.setattr(idempotency, "begin", broken)
    assert post(client).status_code == 200
    assert s["calls"] == 1


def test_body_hash_ignores_key_order():
    assert idempotency.body_hash({"a": 1, "b": [1, 2]}) == idempotency.body_hash({"b": [1, 2], "a": 1})
    assert idempotency.body_hash({"a": 1}) != idempotency.body_hash({"a": 2})
