"""Router: preference order, failover rules, breaker skipping, baseline mode."""

import pytest

from gateway import breaker, config, hooks, providers
from gateway.config import REQUEST_CLASSES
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
    state = {"script": {}, "calls": [], "failovers": [], "blocked": set()}

    async def fake_call_provider(dep, messages, params, cls, ctx):
        state["calls"].append(dep.provider)
        outcome = state["script"].get(dep.provider, "success")
        if outcome != "success":
            raise ProviderError(dep.provider, outcome)
        return CallResult(resp=None, provider=dep.provider, model=dep.model,
                          cost_usd=0.0, latency_ms=1.0, input_tokens=1, output_tokens=1)

    async def fake_allow(self):
        return self.provider not in state["blocked"]

    monkeypatch.setattr(providers, "call_provider", fake_call_provider)
    monkeypatch.setattr(breaker.CircuitBreaker, "allow", fake_allow)
    monkeypatch.setattr(hooks, "on_failover", lambda f, t, c: state["failovers"].append((f, t, c)))
    monkeypatch.setattr(config, "FAILOVER_ENABLED", True)
    return state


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
