"""Callbacks fired after every provider call. No-ops for now; later steps plug in here."""

import logging

log = logging.getLogger(__name__)


async def on_outcome(provider: str, request_class: str, outcome: str, latency_ms: float) -> None:
    # Steps 2A (health window), 2B (metrics) and 3A (breaker) will be called from here
    log.debug("outcome provider=%s class=%s outcome=%s latency_ms=%.0f", provider, request_class, outcome, latency_ms)


def on_client_result(request_class: str, status_code: int) -> None:
    # Step 2B turns this into the availability metric
    log.debug("client_result class=%s status=%d", request_class, status_code)


def on_failover(from_provider: str, to_provider: str, request_class: str) -> None:
    log.debug("failover class=%s from=%s to=%s", request_class, from_provider, to_provider)


def on_cost(
    tenant: str,
    feature: str,
    provider: str,
    cost_usd: float,
    input_tokens: int,
    output_tokens: int,
) -> None:
    log.debug(
        "cost tenant=%s feature=%s provider=%s cost_usd=%.6f in=%d out=%d",
        tenant, feature, provider, cost_usd, input_tokens, output_tokens,
    )
