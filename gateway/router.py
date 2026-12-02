"""Pick providers for a request class and fail over between them.

Deployments are tried in the class's preference order. A provider is skipped
when its breaker is open (or half-open and this request isn't picked as a
probe), or when it already failed earlier in this same request (a class may
list two models from one provider; a dead provider is tried only once).

Provider-side failures (FAILOVER_ON: COUNTED_FAILURES plus content_filter)
move on to the next deployment; caller-side failures (bad_request,
context_window) are raised at once, because another provider would reject
them too.
"""

import logging
from typing import TYPE_CHECKING, Any

from gateway import breaker, config, hooks, providers
from gateway.config import RequestClass
from gateway.outcomes import FAILOVER_ON
from gateway.providers import CallResult, ProviderError

if TYPE_CHECKING:
    from gateway.main import Ctx

# uvicorn's logger, so INFO lines (skips, probes) show up in the gateway's console.
log = logging.getLogger("uvicorn.error")


class AllProvidersDegraded(Exception):
    def __init__(
        self,
        request_class: str,
        last_error: ProviderError | None = None,
        reasons: dict[str, str] | None = None,
    ) -> None:
        self.request_class = request_class
        self.last_error = last_error
        self.reasons = dict(reasons or {})  # provider -> why it was skipped or failed
        if self.reasons:
            detail = " (" + ", ".join(f"{p}: {why}" for p, why in self.reasons.items()) + ")"
        elif last_error:
            detail = f" (last: {last_error.provider} {last_error.outcome})"
        else:
            detail = ""
        super().__init__(f"All providers degraded for class {request_class!r}{detail}")


async def route(
    messages: list[dict],
    params: dict[str, Any],
    cls: RequestClass,
    ctx: "Ctx",
) -> CallResult:
    primary = cls.deployments[0]

    # Benchmark baseline: one provider, no breaker, no failover.
    if not config.FAILOVER_ENABLED:
        return await providers.call_provider(primary, messages, params, cls, ctx)

    # Step 3C: hedge the first attempt (classes with hedge_after_s set)

    decisions: dict[str, breaker.Decision] = {}  # one breaker check per provider per request
    reasons: dict[str, str] = {}  # provider -> why it was skipped or failed
    failed: set[str] = set()
    last_error: ProviderError | None = None

    for dep in cls.deployments:
        provider = dep.provider
        if provider in failed:
            continue  # already failed in this request; don't try a second model from it

        if provider not in decisions:
            decisions[provider] = await breaker.get_breaker(provider).decide()
            if decisions[provider] == "skip":
                reasons[provider] = "breaker open"
                log.info("skip %s (breaker open) request_id=%s", provider, ctx.request_id)
            elif decisions[provider] == "probe":
                log.info("probe -> %s request_id=%s", provider, ctx.request_id)
        if decisions[provider] == "skip":
            continue

        try:
            result = await providers.call_provider(dep, messages, params, cls, ctx)
        except ProviderError as exc:
            if exc.outcome not in FAILOVER_ON:
                raise  # the caller's fault; another provider won't help
            failed.add(provider)
            reasons[provider] = f"failed: {exc.outcome}"
            last_error = exc
            log.warning("failover: %s %s -> trying next", provider, exc.outcome)
            continue

        if result.provider != primary.provider:
            hooks.on_failover(primary.provider, result.provider, cls.name)
        return result

    exc = AllProvidersDegraded(cls.name, last_error, reasons)
    log.warning("%s request_id=%s", exc, ctx.request_id)
    raise exc from last_error
