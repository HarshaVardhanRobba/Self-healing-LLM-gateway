"""Pick providers for a request class and fail over between them.

Deployments are tried in the class's preference order. A provider is skipped
when its breaker is open (or half-open and this request isn't picked as a
probe), or when it already failed earlier in this same request (a class may
list two models from one provider; a dead provider is tried only once).

Provider-side failures (FAILOVER_ON: COUNTED_FAILURES plus content_filter)
move on to the next deployment; caller-side failures (bad_request,
context_window) are raised at once, because another provider would reject
them too.

Classes with hedge_after_ms set (only "fast") hedge the first attempt: if the
primary hasn't answered after hedge_after_ms, a backup call to the next
provider starts and the first success wins. See hedged_call().
"""

import asyncio
import logging
from typing import TYPE_CHECKING, Any

from gateway import breaker, config, hooks, metrics, providers
from gateway.config import Deployment, RequestClass
from gateway.outcomes import FAILOVER_ON
from gateway.providers import CallResult, ProviderError

if TYPE_CHECKING:
    from gateway.main import Ctx

# uvicorn's logger, so INFO lines (skips, probes, hedges) show up in the gateway's console.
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


# --- Hedging ---------------------------------------------------------------


async def _cancel_and_wait(*tasks: "asyncio.Task | None") -> None:
    """Cancel unfinished tasks and await all of them, so none is left pending."""
    live = [t for t in tasks if t is not None]
    for t in live:
        if not t.done():
            t.cancel()
    await asyncio.gather(*live, return_exceptions=True)


async def hedged_call(
    primary: Deployment,
    backup: Deployment,
    messages: list[dict],
    params: dict[str, Any],
    cls: RequestClass,
    ctx: "Ctx",
) -> CallResult:
    """Call primary; if it hasn't answered after hedge_after_ms, race backup against it.

    The first call to SUCCEED wins and the other is cancelled. call_provider
    re-raises CancelledError without recording an outcome, so a cancelled loser
    never counts against its provider's health or breaker.

    Raises the last ProviderError if both fail (a caller-side error from the
    primary before the hedge fires is raised at once). The raised error carries
    `.hedge_errors`, every ProviderError seen, so route() can report both.
    """
    assert cls.hedge_after_ms is not None
    call = providers.call_provider
    first = asyncio.create_task(call(primary, messages, params, cls, ctx))
    second: asyncio.Task | None = None
    errors: list[ProviderError] = []

    try:
        # 1. Give the primary hedge_after_ms on its own. shield() keeps it
        #    running when wait_for times out.
        try:
            result = await asyncio.wait_for(asyncio.shield(first), timeout=cls.hedge_after_ms / 1000)
        except ProviderError as exc:
            if exc.outcome not in FAILOVER_ON:
                raise
            # Failed fast, before the hedge fired: plain failover, no hedge counted.
            errors.append(exc)
            log.warning("failover: %s %s -> trying next", primary.provider, exc.outcome)
            try:
                return await call(backup, messages, params, cls, ctx)
            except ProviderError as exc2:
                errors.append(exc2)
                exc2.hedge_errors = errors
                raise
        except asyncio.TimeoutError:
            pass
        else:
            metrics.gw_hedge_wins_total.labels(provider=primary.provider, role="no_hedge").inc()
            return result

        # 2. Primary is slow: fire the hedge. The loser gets cancelled, so its
        #    cost is unknown; this log line is what hedge cost is estimated from
        #    (hedge rate x average call cost).
        metrics.gw_hedges_total.labels(request_class=cls.name).inc()
        log.info(
            "hedge fired class=%s primary=%s backup=%s after_ms=%d request_id=%s",
            cls.name, primary.provider, backup.provider, cls.hedge_after_ms, ctx.request_id,
        )
        second = asyncio.create_task(call(backup, messages, params, cls, ctx))
        role = {first: ("primary", primary), second: ("hedge", backup)}

        # 3. Race: first success wins; one failure means wait for the other.
        pending: set[asyncio.Task] = {first, second}
        while pending:
            done, pending = await asyncio.wait(pending, return_when=asyncio.FIRST_COMPLETED)
            # If both finish in the same tick, prefer the primary.
            for task in sorted(done, key=lambda t: role[t][0] != "primary"):
                exc = task.exception()
                if exc is None:
                    name, dep = role[task]
                    metrics.gw_hedge_wins_total.labels(provider=dep.provider, role=name).inc()
                    return task.result()
                if not isinstance(exc, ProviderError):
                    raise exc
                errors.append(exc)
                log.warning("hedge: %s %s, waiting for the other call", exc.provider, exc.outcome)

        last = errors[-1]
        last.hedge_errors = errors
        raise last
    finally:
        await _cancel_and_wait(first, second)


# --- Routing ---------------------------------------------------------------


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

    decisions: dict[str, breaker.Decision] = {}  # one breaker check per provider per request
    reasons: dict[str, str] = {}  # provider -> why it was skipped or failed
    failed: set[str] = set()
    last_error: ProviderError | None = None

    async def usable(dep: Deployment) -> bool:
        """Not already failed in this request, and its breaker lets us through."""
        provider = dep.provider
        if provider in failed:
            return False  # don't try a second model from a provider that just failed
        if provider not in decisions:
            decisions[provider] = await breaker.get_breaker(provider).decide()
            if decisions[provider] == "skip":
                reasons[provider] = "breaker open"
                log.info("skip %s (breaker open) request_id=%s", provider, ctx.request_id)
            elif decisions[provider] == "probe":
                log.info("probe -> %s request_id=%s", provider, ctx.request_id)
        return decisions[provider] != "skip"

    deps = cls.deployments
    first_attempt = True
    i = 0
    while i < len(deps):
        dep = deps[i]
        i += 1
        if not await usable(dep):
            continue

        if first_attempt and cls.hedge_after_ms is not None:
            # The next usable deployment from a different provider is the backup.
            backup, j = None, i
            while j < len(deps):
                cand = deps[j]
                j += 1
                if cand.provider != dep.provider and await usable(cand):
                    backup = cand
                    break
            if backup is not None:
                first_attempt = False
                try:
                    result = await hedged_call(dep, backup, messages, params, cls, ctx)
                except ProviderError as exc:
                    if exc.outcome not in FAILOVER_ON:
                        raise  # the caller's fault; another provider won't help
                    for err in getattr(exc, "hedge_errors", [exc]):
                        failed.add(err.provider)
                        reasons[err.provider] = f"failed: {err.outcome}"
                    last_error = exc
                    i = j  # move past both the primary and the backup
                    continue
                if result.provider != primary.provider:
                    hooks.on_failover(primary.provider, result.provider, cls.name)
                return result
            # Only one usable provider: nothing to hedge with, call it normally.

        first_attempt = False
        try:
            result = await providers.call_provider(dep, messages, params, cls, ctx)
        except ProviderError as exc:
            if exc.outcome not in FAILOVER_ON:
                raise  # the caller's fault; another provider won't help
            failed.add(dep.provider)
            reasons[dep.provider] = f"failed: {exc.outcome}"
            last_error = exc
            log.warning("failover: %s %s -> trying next", dep.provider, exc.outcome)
            continue

        if result.provider != primary.provider:
            hooks.on_failover(primary.provider, result.provider, cls.name)
        return result

    exc = AllProvidersDegraded(cls.name, last_error, reasons)
    log.warning("%s request_id=%s", exc, ctx.request_id)
    raise exc from last_error
