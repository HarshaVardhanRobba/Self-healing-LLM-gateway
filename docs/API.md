# API and code map

[← Back to README](../README.md)

Interactive docs while the gateway runs: http://localhost:8000/docs

## Endpoints

| Method | Path | Auth | Purpose |
|---|---|---|---|
| POST | `/v1/chat/completions` | tenant key | Chat completion (OpenAI format); optional `Idempotency-Key` |
| POST | `/v1/jobs` | tenant key | Queue deferrable work (`Idempotency-Key` required); `202`, or `200` for a repeated key |
| GET | `/v1/jobs/{job_id}` | tenant key | Job status and result, only the caller's own jobs |
| GET | `/v1/jobs?status=&limit=` | tenant key | The caller's jobs, newest first (`limit` 1 to 200, default 50) |
| GET | `/v1/usage/{run_id}` | tenant key | `cost_usd`, `calls`, `interactive_calls`, `job_calls`, `failovers` |
| GET | `/healthz` | none | Liveness and Redis reachability |
| GET | `/health/providers` | none | Per-provider window: total, error rate, p50, p95, p99, outcomes |
| GET | `/metrics` | none | Prometheus metrics |
| GET | `/admin/breakers` | admin key | Breaker state per provider |
| POST | `/admin/breakers/{provider}/reset` | admin key | Force a breaker closed |
| GET | `/admin/chaos` | admin key | Active faults |
| POST | `/admin/chaos/{provider}` | admin key | Inject a fault |
| DELETE | `/admin/chaos/{provider}` | admin key | Clear it |

Provider names: `nvidia_nim`, `openai`, `gemini`.

## Headers

Tenant endpoints:

| Header | Required | Meaning |
|---|---|---|
| `Authorization: Bearer <key>` | yes | identifies the tenant |
| `X-Feature` | yes | what the spend is for |
| `X-Request-Id` | yes | your id for the call |
| `X-Run-Id` | no | groups calls for `/v1/usage` (kept 7 days) |
| `Idempotency-Key` | jobs: yes; chat: no | up to 255 characters |

Admin endpoints: `X-Admin-Key`.

Chat response headers: `X-Gateway-Provider`, `X-Gateway-Model`, `X-Gateway-Cost-USD`, `X-Gateway-Latency-Ms`,
`X-Request-Id`; `X-Idempotent-Replay: true` on a replay.

## Request body

The OpenAI chat format. `model` is a request class: `fast`, `smart` or `bulk`. Other fields (tools, `tool_choice`,
`response_format`, `max_tokens`, `temperature`, ...) are passed through; a parameter a provider's model does not
accept is dropped. `stream: true` is not supported.

Fault body for `POST /admin/chaos/{provider}`:

| Field | Values |
|---|---|
| `error_rate` | 0 to 1 (required) |
| `latency_ms` | 0 to 120000 |
| `error_type` | `rate_limit`, `timeout`, `server_error`, `connection`, `auth`, `content_filter` |
| `duration_s` | optional; the fault clears itself |

## Errors

Every error uses the OpenAI shape:

```json
{"error": {"message": "...", "type": "invalid_request_error", "code": "missing_header"}}
```

| Status | Code | When |
|---|---|---|
| 400 | `missing_header` | no `X-Feature` or `X-Request-Id` |
| 400 | `idempotency_key_required`, `invalid_idempotency_key` | job without a key, or a key over 255 characters |
| 400 | `unknown_request_class`, `streaming_not_supported` | bad `model`, or `stream: true` |
| 400 | `bad_request`, `context_window`, `content_filter` | the request itself was rejected |
| 400 | `invalid_status` | unknown job status filter |
| 401 | `invalid_api_key` | missing or wrong tenant key |
| 403 | `forbidden` | missing or wrong admin key |
| 404 | `job_not_found`, `run_not_found`, `unknown_provider` | |
| 409 | `idempotency_in_progress` | same key still running (`Retry-After: 2`) |
| 422 | `idempotency_key_reused` | same key, different body |
| 422 | `invalid_request` | body failed validation |
| 502 | the outcome, e.g. `server_error` | upstream failure with failover off |
| 503 | `all_providers_degraded` | no provider available (`Retry-After: 10`) |

## Code map

| Path | What it does |
|---|---|
| `gateway/main.py` | HTTP API: chat, jobs, usage, health, metrics, admin |
| `gateway/router.py` | provider order per class, breaker skipping, failover, hedged requests |
| `gateway/breaker.py`, `gateway/health.py` | circuit breaker and sliding health window, both in Redis |
| `gateway/providers.py`, `gateway/outcomes.py` | one provider call through LiteLLM, outcome classification, cost |
| `gateway/jobs.py`, `gateway/worker.py` | job storage and the background worker |
| `gateway/idempotency.py`, `gateway/usage.py` | idempotent chat, per-run usage totals |
| `gateway/chaos.py`, `gateway/metrics.py` | fault injection, Prometheus metrics |
| `gateway/hooks.py` | called after every call: logs, metrics, health, breaker |
| `gateway/config.py`, `gateway/schemas.py`, `gateway/redis_client.py` | settings, request types, Redis client |
| `ops/` | Prometheus config, Grafana datasource and dashboard |
| `scripts/` | smoke test, stack check, chaos CLI, load generator, benchmark and report |
