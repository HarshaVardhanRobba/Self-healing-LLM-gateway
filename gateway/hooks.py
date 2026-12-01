"""Callbacks fired after every provider call: health window, Prometheus metrics, circuit breaker."""

import logging

from gateway import breaker, health, metrics

log = logging.getLogger(__name__)


async def on_outcome(provider: str, request_class: str, outcome: str, latency_ms: float) -> None:
    log.debug("outcome provider=%s class=%s outcome=%s latency_ms=%.0f", provider, request_class, outcome, latency_ms)
    metrics.gw_requests_total.labels(provider=provider, request_class=request_class, outcome=outcome).inc()
    metrics.gw_request_latency_seconds.labels(provider=provider, request_class=request_class).observe(latency_ms / 1000)
    await health.record(provider, outcome, latency_ms)
    # After health.record, so the breaker's snapshot includes this call.
    # on_result logs and swallows Redis errors itself.
    await breaker.get_breaker(provider).on_result(outcome)


def on_client_result(request_class: str, status_code: int) -> None:
    log.debug("client_result class=%s status=%d", request_class, status_code)
    metrics.gw_client_results_total.labels(request_class=request_class, status=str(status_code)).inc()


def on_failover(from_provider: str, to_provider: str, request_class: str) -> None:
    log.debug("failover class=%s from=%s to=%s", request_class, from_provider, to_provider)
    metrics.gw_failovers_total.labels(
        from_provider=from_provider, to_provider=to_provider, request_class=request_class
    ).inc()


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
    if cost_usd > 0:
        metrics.gw_cost_usd_total.labels(tenant=tenant, feature=feature, provider=provider).inc(cost_usd)
    for kind, count in (("input", input_tokens), ("output", output_tokens)):
        if count > 0:
            metrics.gw_tokens_total.labels(tenant=tenant, feature=feature, provider=provider, kind=kind).inc(count)
