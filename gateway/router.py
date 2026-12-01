"""Pick providers for a request class and fail over between them.

Deployments are tried in the class's preference order, skipping providers
whose breaker is open. Provider-side failures (FAILOVER_ON) move on to the
next deployment; caller-side failures (bad_request, context_window) are
raised at once, because another provider would reject them too.
"""

import logging
from typing import TYPE_CHECKING, Any

from gateway import breaker, config, hooks, providers
from gateway.config import RequestClass
from gateway.outcomes import FAILOVER_ON
from gateway.providers import CallResult, ProviderError

if TYPE_CHECKING:
    from gateway.main import Ctx

log = logging.getLogger(__name__)


class AllProvidersDegraded(Exception):
    def __init__(self, request_class: str, last_error: ProviderError | None = None) -> None:
        detail = f" (last: {last_error.provider} {last_error.outcome})" if last_error else ""
        super().__init__(f"All providers degraded for class {request_class!r}{detail}")
        self.request_class = request_class
        self.last_error = last_error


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

    candidates = [d for d in cls.deployments if await breaker.get_breaker(d.provider).allow()]
    if not candidates:
        raise AllProvidersDegraded(cls.name)

    # Step 3C: hedge the first attempt (classes with hedge_after_s set)

    last_error: ProviderError | None = None
    for dep in candidates:
        try:
            result = await providers.call_provider(dep, messages, params, cls, ctx)
        except ProviderError as exc:
            if exc.outcome not in FAILOVER_ON:
                raise  # the caller's fault; another provider won't help
            last_error = exc
            log.warning("failover: %s %s -> trying next", exc.provider, exc.outcome)
            continue

        if result.provider != primary.provider:
            hooks.on_failover(primary.provider, result.provider, cls.name)
        return result

    raise AllProvidersDegraded(cls.name, last_error) from last_error
