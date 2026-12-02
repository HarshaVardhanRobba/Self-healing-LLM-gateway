"""Prometheus metrics for the gateway and worker, defined once per process.

Every metric lives here at module level so it is registered exactly once in
prometheus_client's default REGISTRY. Labels are low-cardinality only
(provider, request class, outcome, tenant, feature): never request_id or
run_id, which would create a new time series per request.

The gateway exposes these on GET /metrics; the worker exposes them on :9101
via start_http_server.

Process model: run uvicorn with a SINGLE worker process (the default, as in
docker-compose.yml). Each process keeps its own in-memory counters, so with
`--workers N` every scrape would hit a random process and see only its share.
Multiple processes would need prometheus_client's multiprocess mode
(PROMETHEUS_MULTIPROC_DIR + MultiProcessCollector).
"""

from prometheus_client import Counter, Gauge, Histogram

from gateway.config import PROVIDERS

LATENCY_BUCKETS_S = (0.25, 0.5, 1, 2, 4, 8, 15, 30, 60, 120)

# Values for gw_circuit_state.
CIRCUIT_CLOSED, CIRCUIT_HALF_OPEN, CIRCUIT_OPEN = 0, 1, 2

# --- Provider calls ----------------------------------------------------------

gw_requests_total = Counter(
    "gw_requests_total",
    "Provider calls by outcome",
    ["provider", "request_class", "outcome"],
)
"""One per provider call (including failed attempts and hedges).
Dashboard: requests/sec and error rate per provider."""

gw_request_latency_seconds = Histogram(
    "gw_request_latency_seconds",
    "Provider call latency in seconds",
    ["provider", "request_class"],
    buckets=LATENCY_BUCKETS_S,
)
"""Latency of each provider call, success or failure.
Dashboard: p50/p95/p99 latency per provider via histogram_quantile."""

# --- Circuit breaker (step 3A) -------------------------------------------------

gw_circuit_state = Gauge(
    "gw_circuit_state",
    "Circuit breaker state: 0=closed 1=half_open 2=open",
    ["provider"],
)
"""Current breaker state per provider.
Dashboard: state timeline showing when each provider was cut off and recovered."""

gw_breaker_transitions_total = Counter(
    "gw_breaker_transitions_total",
    "Circuit breaker state transitions",
    ["provider", "to_state"],
)
"""Each breaker state change.
Dashboard: flapping detection (many transitions in a short time)."""

# --- Failover and hedging ----------------------------------------------------

gw_failovers_total = Counter(
    "gw_failovers_total",
    "Requests served by a provider other than the class's first choice",
    ["from_provider", "to_provider", "request_class"],
)
"""Failovers from the preferred provider to a fallback.
Dashboard: failover rate and which fallback paths carry traffic."""

gw_hedges_total = Counter(
    "gw_hedges_total",
    "Hedged (duplicate) requests started",
    ["request_class"],
)
"""Hedge requests fired after hedge_after_ms (step 3C).
Dashboard: hedge rate, i.e. how often latency forced a second call."""

gw_hedge_wins_total = Counter(
    "gw_hedge_wins_total",
    "Which call won a hedged race",
    ["provider", "role"],
)
"""Who served each hedge-eligible request; role = no_hedge (primary answered before
hedge_after_ms) | primary | hedge (step 3C).
Dashboard: whether hedging actually pays off."""

# --- Queue (step 4C) -------------------------------------------------------------

gw_queue_depth = Gauge(
    "gw_queue_depth",
    "Jobs waiting in the bulk queue",
)
"""Pending bulk jobs (step 4C).
Dashboard: backlog size and whether the worker keeps up."""

# --- Cost and tokens -----------------------------------------------------------

gw_cost_usd_total = Counter(
    "gw_cost_usd_total",
    "Provider spend in USD",
    ["tenant", "feature", "provider"],
)
"""Spend per successful call.
Dashboard: cost by tenant and feature, and burn rate per provider."""

gw_tokens_total = Counter(
    "gw_tokens_total",
    "Tokens used, by kind (input | output)",
    ["tenant", "feature", "provider", "kind"],
)
"""Input and output tokens per successful call.
Dashboard: token volume by tenant/feature, and input/output mix."""

# --- Client-facing results -----------------------------------------------------

gw_client_results_total = Counter(
    "gw_client_results_total",
    "HTTP status returned to clients for chat completions",
    ["request_class", "status"],
)
"""What the client saw, after all failover (status "200" | "400" | "502" | "503").
Dashboard: client availability = 200s / all; the SLO metric."""


for _provider in PROVIDERS:
    gw_circuit_state.labels(provider=_provider).set(CIRCUIT_CLOSED)
