"""Call ONE provider deployment and classify the result.

The router (step 1D) decides which deployment to try; this module makes the
call, times it, turns any failure into an outcome label, and reports the
outcome and cost through gateway.hooks.
"""

import asyncio
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any

import litellm

from gateway import chaos, hooks
from gateway.config import Deployment, RequestClass
from gateway.outcomes import COUNTED_FAILURES, FAILOVER_ON, OUTCOMES  # noqa: F401 - re-exported

if TYPE_CHECKING:
    from gateway.main import Ctx

log = logging.getLogger(__name__)


def classify(exc: BaseException) -> str:
    """Map an exception to an outcome label.

    Order matters: LiteLLM's exception classes subclass each other
    (Timeout is an APIConnectionError; ContentPolicyViolationError and
    ContextWindowExceededError are BadRequestErrors), so the most specific
    checks come first.
    """
    outcome = getattr(exc, "outcome", None)
    if isinstance(outcome, str):
        return outcome
    if isinstance(exc, (asyncio.TimeoutError, litellm.Timeout)):
        return "timeout"
    if isinstance(exc, litellm.RateLimitError):
        return "rate_limit"
    if isinstance(exc, litellm.ContentPolicyViolationError):
        return "content_filter"
    if isinstance(exc, litellm.ContextWindowExceededError):
        return "context_window"
    if isinstance(exc, litellm.AuthenticationError):
        return "auth"
    if isinstance(exc, litellm.BadRequestError):
        return "bad_request"
    if isinstance(exc, litellm.APIConnectionError):
        return "connection"
    return "server_error"


# --- Types -------------------------------------------------------------------


class ProviderError(Exception):
    def __init__(self, provider: str, outcome: str, message: str = "") -> None:
        super().__init__(message or f"{provider}: {outcome}")
        self.provider = provider
        self.outcome = outcome


@dataclass
class CallResult:
    resp: Any  # litellm.ModelResponse
    provider: str
    model: str
    cost_usd: float
    latency_ms: float
    input_tokens: int
    output_tokens: int


# --- The call ----------------------------------------------------------------

_unpriced_models: set[str] = set()


def _cost(resp: Any, model: str) -> float:
    """USD cost of one call, priced by the model string we SENT (e.g. "nvidia_nim/nvidia/nemotron-3.5-bolt-e4b").

    completion_cost() is tried first because it also handles cached and other
    special token types. It prices by the provider recorded in the response,
    though, and some providers report a different one: Groq returns
    model="openai/gpt-oss-20b" tagged as provider "openai", which isn't in
    LiteLLM's price map. Then we fall back to cost_per_token() with our own
    model string and the response's token counts.
    """
    try:
        return float(litellm.completion_cost(completion_response=resp, model=model) or 0.0)
    except Exception:  # noqa: BLE001 - fall through to token pricing
        pass
    try:
        usage = getattr(resp, "usage", None)
        prompt_cost, completion_cost = litellm.cost_per_token(
            model=model,
            prompt_tokens=int(getattr(usage, "prompt_tokens", 0) or 0),
            completion_tokens=int(getattr(usage, "completion_tokens", 0) or 0),
        )
        return float(prompt_cost + completion_cost)
    except Exception as exc:  # noqa: BLE001 - unknown price must never fail a call
        if model not in _unpriced_models:
            _unpriced_models.add(model)
            log.warning("no price for model %s, recording cost as 0.0 (%s)", model, exc)
        return 0.0


async def call_provider(
    dep: Deployment,
    messages: list[dict],
    params: dict[str, Any],
    cls: RequestClass,
    ctx: "Ctx",
) -> CallResult:
    started = time.perf_counter()

    def elapsed_ms() -> float:
        return (time.perf_counter() - started) * 1000

    async def attempt() -> Any:
        # Chaos runs inside the timeout, so injected latency above timeout_s is a real timeout.
        await chaos.maybe_inject(dep.provider)
        return await litellm.acompletion(
            model=dep.model,
            messages=messages,
            api_base=dep.api_base,
            num_retries=0,
            # A client's params target the class, not one provider. Drop the ones this
            # model rejects (e.g. temperature=0 on a reasoning model) instead of failing:
            # otherwise a failover to that provider turns an outage into a 400.
            drop_params=True,
            **params,
        )

    try:
        resp = await asyncio.wait_for(attempt(), timeout=cls.timeout_s)
    except asyncio.CancelledError:
        # A cancelled hedge isn't the provider's fault: record nothing.
        raise
    except Exception as exc:
        outcome = classify(exc)
        await hooks.on_outcome(dep.provider, cls.name, outcome, elapsed_ms())
        raise ProviderError(dep.provider, outcome, str(exc)) from exc

    latency_ms = elapsed_ms()
    await hooks.on_outcome(dep.provider, cls.name, "success", latency_ms)

    cost_usd = _cost(resp, dep.model)
    usage = getattr(resp, "usage", None)
    input_tokens = int(getattr(usage, "prompt_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "completion_tokens", 0) or 0)
    hooks.on_cost(ctx.tenant, ctx.feature, dep.provider, cost_usd, input_tokens, output_tokens)

    return CallResult(
        resp=resp,
        provider=dep.provider,
        model=dep.model,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
    )
