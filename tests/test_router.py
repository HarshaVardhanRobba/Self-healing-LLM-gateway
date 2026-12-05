"""Router: preference order, failover rules, breaker skipping, baseline mode."""

import logging

import pytest

from gateway import breaker, config, hooks, providers
from gateway.config import REQUEST_CLASSES, Deployment, RequestClass
from gateway.main import Ctx
from gateway.providers import CallResult, ProviderError
from gateway.router import AllProvidersDegraded, route

CLS = REQUEST_CLASSES["smart"]
FIRST, SECOND, THIRD = (d.provider for d in CLS.deployments)
CTX = Ctx(tenant="t", feature="f", request_id="r")
MSGS = [{"role": "user", "content": "hi"}]


@pytest.fixture
def setup(monkeypatch):
    """Script per-provider behaviour; record calls and failovers."""
    state = {"script": {}, "calls": [], "models": [], "failovers": [], "blocked": set(), "probing": set()}

    async def fake_call_provider(dep, messages, params, cls, ctx):
        state["calls"].append(dep.provider)
        state["models"].append(dep.model)
        outcome = state["script"].get(dep.provider, "success")
        if outcome != "success":
            raise ProviderError(dep.provider, outcome)
        return CallResult(resp=None, provider=dep.provider, model=dep.model,
                          cost_usd=0.0, latency_ms=1.0, input_tokens=1, output_tokens=1)

    async def fake_decide(self):
        if self.provider in state["blocked"]:
            return "skip"
        return "probe" if self.provider in state["probing"] else "allow"

    monkeypatch.setattr(providers, "call_provider", fake_call_provider)
    monkeypatch.setattr(breaker.CircuitBreaker, "decide", fake_decide)
    monkeypatch.setattr(hooks, "on_failover", lambda f, t, c: state["failovers"].append((f, t, c)))
    monkeypatch.setattr(config, "FAILOVER_ENABLED", True)
    return state


@pytest.fixture(autouse=True)
def info_logs(caplog):
    caplog.set_level(logging.INFO)


async def test_first_provider_succeeds(setup):
    result = await route(MSGS, {}, CLS, CTX)
    assert result.provider == FIRST
    assert setup["calls"] == [FIRST]
    assert setup["failovers"] == []


async def test_server_error_fails_over_to_second(setup):
    setup["script"][FIRST] = "server_error"
    result = await route(MSGS, {}, CLS, CTX)
    assert result.provider == SECOND
    assert setup["calls"] == [FIRST, SECOND]
    assert setup["failovers"] == [(FIRST, SECOND, "smart")]


@pytest.mark.parametrize("outcome", ["bad_request", "context_window"])
async def test_caller_error_is_not_failed_over(setup, outcome):
    setup["script"][FIRST] = outcome
    with pytest.raises(ProviderError) as info:
        await route(MSGS, {}, CLS, CTX)
    assert info.value.outcome == outcome
    assert setup["calls"] == [FIRST]


async def test_all_time_out(setup):
    setup["script"].update({FIRST: "timeout", SECOND: "timeout", THIRD: "timeout"})
    with pytest.raises(AllProvidersDegraded) as info:
        await route(MSGS, {}, CLS, CTX)
    assert setup["calls"] == [FIRST, SECOND, THIRD]
    assert info.value.request_class == "smart"
    assert info.value.last_error.provider == THIRD
    assert info.value.__cause__ is info.value.last_error


async def test_open_breaker_is_skipped(setup):
    setup["blocked"].add(FIRST)
    result = await route(MSGS, {}, CLS, CTX)
    assert setup["calls"] == [SECOND]
    assert result.provider == SECOND
    assert setup["failovers"] == [(FIRST, SECOND, "smart")]


async def test_all_breakers_open(setup):
    setup["blocked"].update({FIRST, SECOND, THIRD})
    with pytest.raises(AllProvidersDegraded) as info:
        await route(MSGS, {}, CLS, CTX)
    assert info.value.last_error is None
    assert setup["calls"] == []


async def test_failover_disabled_tries_only_first(setup, monkeypatch):
    monkeypatch.setattr(config, "FAILOVER_ENABLED", False)
    setup["script"][FIRST] = "server_error"
    setup["blocked"].add(FIRST)  # baseline ignores the breaker too
    with pytest.raises(ProviderError) as info:
        await route(MSGS, {}, CLS, CTX)
    assert info.value.outcome == "server_error"
    assert setup["calls"] == [FIRST]


def test_get_breaker_is_cached():
    assert breaker.get_breaker("openai") is breaker.get_breaker("openai")
    assert breaker.get_breaker("openai") is not breaker.get_breaker("gemini")


# --- Step 3B: tightened failover rules ------------------------------------------


async def test_open_breaker_on_primary_served_by_secondary_and_counted(setup, caplog):
    setup["blocked"].add(FIRST)
    result = await route(MSGS, {}, CLS, CTX)
    assert result.provider == SECOND
    assert setup["calls"] == [SECOND]  # primary never called
    assert setup["failovers"] == [(FIRST, SECOND, "smart")]
    assert caplog.text.count(f"skip {FIRST} (breaker open)") == 1


async def test_dead_provider_not_tried_twice(setup):
    a, b = "nvidia_nim", "openai"
    cls = RequestClass(
        name="smart",
        deployments=(
            Deployment(a, f"{a}/model-1"),
            Deployment(a, f"{a}/model-2"),
            Deployment(b, f"{b}/model-1"),
        ),
        timeout_s=10.0,
    )
    setup["script"][a] = "timeout"
    result = await route(MSGS, {}, cls, CTX)
    assert result.provider == b
    assert setup["models"] == [f"{a}/model-1", f"{b}/model-1"]  # model-2 skipped


async def test_second_model_from_healthy_provider_is_still_used(setup):
    """Skipping duplicates only applies after a failure, not to a breaker-open provider check."""
    a = "nvidia_nim"
    cls = RequestClass(
        name="smart",
        deployments=(Deployment(a, f"{a}/model-1"), Deployment(a, f"{a}/model-2")),
        timeout_s=10.0,
    )
    result = await route(MSGS, {}, cls, CTX)
    assert setup["models"] == [f"{a}/model-1"]
    assert result.provider == a


async def test_breaker_checked_and_logged_once_per_provider(setup, caplog):
    a, b = "nvidia_nim", "openai"
    cls = RequestClass(
        name="smart",
        deployments=(Deployment(a, f"{a}/m1"), Deployment(a, f"{a}/m2"), Deployment(b, f"{b}/m1")),
        timeout_s=10.0,
    )
    setup["blocked"].add(a)
    await route(MSGS, {}, cls, CTX)
    assert caplog.text.count(f"skip {a} (breaker open)") == 1
    assert setup["models"] == [f"{b}/m1"]


async def test_content_filter_on_primary_fails_over(setup):
    setup["script"][FIRST] = "content_filter"
    result = await route(MSGS, {}, CLS, CTX)
    assert result.provider == SECOND
    assert setup["calls"] == [FIRST, SECOND]
    assert setup["failovers"] == [(FIRST, SECOND, "smart")]


def test_context_window_on_primary_is_400_without_failover(setup, monkeypatch):
    from fastapi.testclient import TestClient

    from gateway import main

    monkeypatch.setattr(main, "API_KEYS", {"k": "t"})
    setup["script"][FIRST] = "context_window"
    resp = TestClient(main.app).post(
        "/v1/chat/completions",
        headers={"Authorization": "Bearer k", "X-Feature": "f", "X-Request-Id": "r"},
        json={"model": "smart", "messages": [{"role": "user", "content": "hi"}]},
    )
    assert resp.status_code == 400
    assert resp.json()["error"]["code"] == "context_window"
    assert setup["calls"] == [FIRST]
    assert setup["failovers"] == []


async def test_probe_is_logged(setup, caplog):
    setup["probing"].add(FIRST)
    result = await route(MSGS, {}, CLS, CTX)
    assert result.provider == FIRST
    assert f"probe -> {FIRST}" in caplog.text


async def test_all_degraded_lists_every_provider_and_why(setup, caplog):
    setup["blocked"].add(FIRST)
    setup["script"].update({SECOND: "timeout", THIRD: "rate_limit"})
    with pytest.raises(AllProvidersDegraded) as info:
        await route(MSGS, {}, CLS, CTX)
    assert info.value.reasons == {
        FIRST: "breaker open",
        SECOND: "failed: timeout",
        THIRD: "failed: rate_limit",
    }
    line = next(r.getMessage() for r in caplog.records if "All providers degraded" in r.getMessage())
    for provider, why in info.value.reasons.items():
        assert f"{provider}: {why}" in line
