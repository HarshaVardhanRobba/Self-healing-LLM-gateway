"""Prometheus metrics: each hook moves the right counter by the right amount.

Values are read before and after each call, so tests don't depend on order or
on metrics recorded by other test modules.
"""

import logging

import pytest
from prometheus_client import REGISTRY
from fastapi.testclient import TestClient

from gateway import health, hooks
from gateway.config import PROVIDERS


def value(name: str, **labels: str) -> float:
    return REGISTRY.get_sample_value(name, labels) or 0.0


@pytest.fixture(autouse=True)
def no_health_redis(monkeypatch):
    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(health, "record", noop)


async def test_on_outcome_counts_and_observes_latency():
    req = dict(provider="openai", request_class="fast", outcome="timeout")
    lat = dict(provider="openai", request_class="fast")
    before = value("gw_requests_total", **req)
    count_before = value("gw_request_latency_seconds_count", **lat)
    sum_before = value("gw_request_latency_seconds_sum", **lat)
    bucket_before = value("gw_request_latency_seconds_bucket", le="2.0", **lat)

    await hooks.on_outcome("openai", "fast", "timeout", 1500)

    assert value("gw_requests_total", **req) == before + 1
    assert value("gw_request_latency_seconds_count", **lat) == count_before + 1
    assert value("gw_request_latency_seconds_sum", **lat) == pytest.approx(sum_before + 1.5)
    assert value("gw_request_latency_seconds_bucket", le="2.0", **lat) == bucket_before + 1


def test_on_cost_records_cost_and_tokens():
    base = dict(tenant="acme", feature="search", provider="nvidia_nim")
    cost_before = value("gw_cost_usd_total", **base)
    in_before = value("gw_tokens_total", kind="input", **base)
    out_before = value("gw_tokens_total", kind="output", **base)

    hooks.on_cost("acme", "search", "nvidia_nim", 0.0125, 300, 45)

    assert value("gw_cost_usd_total", **base) == pytest.approx(cost_before + 0.0125)
    assert value("gw_tokens_total", kind="input", **base) == in_before + 300
    assert value("gw_tokens_total", kind="output", **base) == out_before + 45


def test_on_cost_skips_zero_values():
    base = dict(tenant="zero-tenant", feature="f", provider="gemini")
    hooks.on_cost("zero-tenant", "f", "gemini", 0.0, 0, 0)
    # No child series created at all for zero values.
    assert REGISTRY.get_sample_value("gw_cost_usd_total", base) is None
    assert REGISTRY.get_sample_value("gw_tokens_total", {**base, "kind": "input"}) is None
    assert REGISTRY.get_sample_value("gw_tokens_total", {**base, "kind": "output"}) is None


def test_on_failover_counts():
    labels = dict(from_provider="nvidia_nim", to_provider="openai", request_class="smart")
    before = value("gw_failovers_total", **labels)
    hooks.on_failover("nvidia_nim", "openai", "smart")
    assert value("gw_failovers_total", **labels) == before + 1


@pytest.mark.parametrize("status", [200, 400, 502, 503])
def test_on_client_result_counts(status):
    labels = dict(request_class="smart", status=str(status))
    before = value("gw_client_results_total", **labels)
    hooks.on_client_result("smart", status)
    assert value("gw_client_results_total", **labels) == before + 1


def test_circuit_state_initialised_closed():
    for provider in PROVIDERS:
        assert REGISTRY.get_sample_value("gw_circuit_state", {"provider": provider}) is not None


def test_metrics_endpoint_serves_prometheus_text():
    from gateway.main import app

    with TestClient(app) as client:
        resp = client.get("/metrics")
    assert resp.status_code == 200
    assert resp.headers["content-type"].startswith("text/plain")
    assert "gw_requests_total" in resp.text
    assert 'gw_circuit_state{provider="openai"}' in resp.text


def test_access_log_filter_drops_metrics_only():
    from gateway.main import _SkipMetricsAccessLog

    f = _SkipMetricsAccessLog()

    def rec(path):
        return logging.LogRecord("uvicorn.access", logging.INFO, "", 0,
                                 '%s - "%s %s HTTP/%s" %d', ("1.2.3.4:5", "GET", path, "1.1", 200), None)

    assert f.filter(rec("/metrics")) is False
    assert f.filter(rec("/metrics?x=1")) is False
    assert f.filter(rec("/healthz")) is True
    assert f.filter(rec("/v1/chat/completions")) is True
