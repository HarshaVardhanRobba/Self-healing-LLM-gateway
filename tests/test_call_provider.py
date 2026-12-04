"""call_provider: success, classified failure, and timeout. No real provider is called."""

import asyncio
from dataclasses import replace

import httpx
import litellm
import pytest

from gateway import hooks, providers
from gateway.config import REQUEST_CLASSES
from gateway.main import Ctx
from gateway.providers import CallResult, ProviderError, call_provider

CLS = REQUEST_CLASSES["fast"]
DEP = CLS.deployments[0]
CTX = Ctx(tenant="t", feature="f", request_id="r")
MSGS = [{"role": "user", "content": "hi"}]


@pytest.fixture
def outcomes(monkeypatch):
    recorded: list[tuple] = []

    async def fake_on_outcome(provider, request_class, outcome, latency_ms):
        recorded.append((provider, request_class, outcome, latency_ms))

    monkeypatch.setattr(hooks, "on_outcome", fake_on_outcome)
    return recorded


def fake_response() -> litellm.ModelResponse:
    return litellm.ModelResponse(
        model="fake",
        choices=[{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
        usage={"prompt_tokens": 7, "completion_tokens": 3, "total_tokens": 10},
    )


async def test_success(monkeypatch, outcomes):
    seen: dict = {}

    async def fake_acompletion(**kwargs):
        seen.update(kwargs)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(litellm, "completion_cost", lambda completion_response, model=None: 0.0123)

    result = await call_provider(DEP, MSGS, {"max_tokens": 5}, CLS, CTX)

    assert isinstance(result, CallResult)
    assert (result.provider, result.model) == (DEP.provider, DEP.model)
    assert (result.input_tokens, result.output_tokens) == (7, 3)
    assert result.cost_usd == pytest.approx(0.0123)
    assert result.latency_ms >= 0
    assert seen["model"] == DEP.model and seen["num_retries"] == 0 and seen["max_tokens"] == 5
    assert seen["drop_params"] is True  # unsupported params are dropped per provider, not a 400
    assert [o[:3] for o in outcomes] == [(DEP.provider, "fast", "success")]


async def test_unknown_price_records_zero(monkeypatch, outcomes):
    async def fake_acompletion(**kwargs):
        return fake_response()

    def no_price(*args, **kwargs):
        raise Exception("model not mapped")

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)
    monkeypatch.setattr(litellm, "completion_cost", no_price)
    monkeypatch.setattr(litellm, "cost_per_token", no_price)

    result = await call_provider(DEP, MSGS, {}, CLS, CTX)
    assert result.cost_usd == 0.0


async def test_cost_priced_by_model_we_sent_when_response_names_another(monkeypatch, outcomes):
    """Groq answers with model="openai/gpt-oss-20b" tagged provider "openai", which isn't
    in LiteLLM's price map; the cost must come from our own model string instead."""
    groq = replace(DEP, provider="groq", model="groq/openai/gpt-oss-20b")

    async def fake_acompletion(**kwargs):
        resp = litellm.ModelResponse(
            model="openai/gpt-oss-20b",
            choices=[{"index": 0, "finish_reason": "stop", "message": {"role": "assistant", "content": "ok"}}],
            usage={"prompt_tokens": 1000, "completion_tokens": 1000, "total_tokens": 2000},
        )
        resp._hidden_params["custom_llm_provider"] = "openai"
        return resp

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    result = await call_provider(groq, MSGS, {}, CLS, CTX)
    in_price, out_price = litellm.cost_per_token(model=groq.model, prompt_tokens=1000, completion_tokens=1000)
    assert result.cost_usd > 0
    assert result.cost_usd == pytest.approx(in_price + out_price)


async def test_rate_limit_raises_provider_error(monkeypatch, outcomes):
    async def fake_acompletion(**kwargs):
        raise litellm.RateLimitError(
            message="slow down", llm_provider=DEP.provider, model=DEP.model,
            response=httpx.Response(429, request=httpx.Request("POST", "https://x")),
        )

    monkeypatch.setattr(litellm, "acompletion", fake_acompletion)

    with pytest.raises(ProviderError) as info:
        await call_provider(DEP, MSGS, {}, CLS, CTX)

    assert (info.value.provider, info.value.outcome) == (DEP.provider, "rate_limit")
    assert isinstance(info.value.__cause__, litellm.RateLimitError)
    assert [o[:3] for o in outcomes] == [(DEP.provider, "fast", "rate_limit")]


async def test_slow_provider_times_out(monkeypatch, outcomes):
    async def slow_acompletion(**kwargs):
        await asyncio.sleep(5)
        return fake_response()

    monkeypatch.setattr(litellm, "acompletion", slow_acompletion)
    short = replace(CLS, timeout_s=0.05)

    with pytest.raises(ProviderError) as info:
        await call_provider(DEP, MSGS, {}, short, CTX)

    assert info.value.outcome == "timeout"
    assert [o[:3] for o in outcomes] == [(DEP.provider, "fast", "timeout")]
    assert outcomes[0][3] < 1000  # gave up at the deadline, not after the sleep


async def test_cancellation_records_nothing(monkeypatch, outcomes):
    async def slow_acompletion(**kwargs):
        await asyncio.sleep(5)

    monkeypatch.setattr(litellm, "acompletion", slow_acompletion)

    task = asyncio.create_task(call_provider(DEP, MSGS, {}, CLS, CTX))
    await asyncio.sleep(0.01)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert outcomes == []
