# Architecture

[← Back to README](../README.md)

## System

```
Research Assistant ─┐                  ┌── NVIDIA NIM
Graph RAG ──────────┼─► Gateway ───────┼── OpenAI       (via LiteLLM)
Load generator ─────┘   FastAPI :8000  └── Gemini
                            │
             Redis: health windows, circuit breakers, job queue,
                    idempotency keys, usage, injected faults
                            │
             Worker (deferrable jobs, backoff + jitter)
                            │
             Prometheus :9090  ──►  Grafana :3000
```

## Interactive path

`POST /v1/chat/completions`

1. The tenant is resolved from the API key. `X-Feature` and `X-Request-Id` are required.
2. If an `Idempotency-Key` is sent, a stored response is replayed instead of calling a provider.
3. The router walks the class's provider list, skipping any whose breaker is open.
4. Each call has the class timeout. A provider-side failure moves to the next provider; a caller error returns at
   once. A provider that failed is not tried again in the same request.
5. If no provider is left, the answer is `503` with `Retry-After: 10`, and the log names why each one was skipped or
   failed.
6. The call's cost is recorded for the tenant, feature and run.

## Deferrable path

`POST /v1/jobs`

1. The request needs an `Idempotency-Key`. A repeated key returns the existing job.
2. The job is stored in Redis (`gw:job:{id}`) and queued in a sorted set (`gw:queue`) scored by when it is due.
3. The worker polls every 0.5 s and claims a job by removing it from the queue (`ZREM` is atomic), with up to 8 jobs
   running at once.
4. It runs the job through the same router, so breakers, failover and hedging apply.
5. A provider-side failure re-queues the job after `random(0, min(300, 2 x 2^attempt))` seconds. After 8 attempts it
   is `dead`. A caller error is `failed` at once.

Job statuses: `queued`, `running`, `retrying`, `done`, `failed`, `dead`.

## Request classes

| Class | Provider order | Timeout | Hedging |
|---|---|---|---|
| `fast` | NVIDIA NIM, OpenAI, Gemini | 10 s | after 1.5 s |
| `smart` | NVIDIA NIM, OpenAI, Gemini | 90 s | none |
| `bulk` | Gemini, OpenAI, NVIDIA NIM | 120 s | none |

## Circuit breaker

```mermaid
stateDiagram-v2
    [*] --> Closed
    Closed --> Open: error rate 50% or more, or p95 over 8 s<br/>(at least 10 calls in 60 s)
    Open --> HalfOpen: 30 s cooldown over
    HalfOpen --> Closed: 3 probes succeed
    HalfOpen --> Open: 1 probe fails
```

| State | Traffic |
|---|---|
| Closed | all requests |
| Open | none |
| Half-open | 10% of requests, as probes |

- State is a Redis hash per provider (`gw:cb:{provider}`), so it survives restarts and is shared by the gateway and
  the worker.
- After closing, only calls made since then are judged, so old failures cannot reopen it.
- Only `rate_limit`, `timeout`, `server_error`, `connection` and `auth` count against a provider.
  `bad_request`, `context_window` and `content_filter` do not. `content_filter` still fails over, because another
  provider may accept the request.

## Hedged requests

Only the `fast` class. If the first call has not answered after 1.5 s, a second provider is called and the first
success wins; the other call is cancelled. If the first call fails before then, the backup is called at once and no
hedge is counted. A cancelled call is never recorded as a provider failure.

## Design decisions

- **Request classes instead of model names.** Each class has its own provider order, timeout and hedging rule, so a
  cheap classification call and a long generation do not fail over the same way.
- **The tenant comes from the API key, not a header.** `X-Feature` and `X-Request-Id` are required, so all spend can
  be attributed.
- **A small error taxonomy.** Only provider-side errors count against health; caller errors return `400` and never
  trigger failover.
- **Breaker state in Redis**, not in process memory.
- **Idempotency keys** are required on jobs and honoured on chat calls, so a retry never duplicates work.
- **Built on [LiteLLM](https://github.com/BerriAI/litellm).** The SDK handles provider normalisation and cost
  calculation. This project adds what LiteLLM's Router does not do: half-open probing (LiteLLM uses a timed
  cooldown), preference lists per request class, hedging, and a queue for deferrable work.

## Production safety

What protects callers and data today. Each item is in the code and covered by tests or the live runs.

**Failure isolation**

- A circuit breaker per provider, shared through Redis by every gateway and worker process.
- A timeout per request class, and a failed provider is never retried within the same request.
- Caller errors (`bad_request`, `context_window`) return `400` at once, so a bad request is not sent to three
  providers.
- When every provider is down the gateway answers immediately with `503` and `Retry-After: 10`.

**Degrading safely when Redis fails**

- Health recording, breaker checks, usage totals and chat idempotency fail open: the error is logged and the request
  is still served, with breakers treated as closed. The job queue needs Redis.

**No duplicate work or double charges**

- Jobs require an `Idempotency-Key` (kept 7 days).
- Chat accepts one: a repeat is replayed, a repeat while the first is running gets `409`, and the same key with a
  different body gets `422`. Pending keys expire after the class timeout times 3.
- Two workers never run the same job. On shutdown, running jobs get up to 30 s to finish and the rest are re-queued
  without counting an attempt.

**Cost control**

- Every call is costed and attributed to tenant, feature and run. Clients enforce budgets from
  `GET /v1/usage/{run_id}`.
- A model with no known price is logged (`no price for model ...`) instead of failing the call.

**Access and tenancy**

- Jobs and usage are scoped to the caller's tenant; another tenant's job is a `404`.
- `/admin/*` needs `X-Admin-Key`, compared in constant time, and is disabled when `ADMIN_KEY` is empty.

**Operations**

- Containers run as a non-root user, with healthchecks and `restart: unless-stopped`; Redis persists with AOF.
- Breaker transitions, hedges and fault-injection changes are logged.

**Not production-ready yet:** worker job leases, unknown-price alerts, per-tenant rate limits, TLS and a hardened
default configuration. As shipped, the stack is meant for one trusted machine.

## What did not work

Found while evaluating against real providers and the two client projects:

- **Groq reports a different model name than the one sent**, so LiteLLM's price lookup failed and Groq calls were
  recorded at $0. Fixed: the gateway prices by the model it sent.
- **Free tiers shaped the benchmark.** Groq allows 30 requests a minute and 1,000 a day, enough for one benchmark set
  a day. A Cohere trial key allows 20 calls a minute and 1,000 a month, and a 0.4 req/s run was rate-limited within a
  minute. A Mistral account with no API plan answered every call with `402`. NVIDIA NIM's free endpoint worked.
  5 req/s is 300 requests a minute, above every free tier, so the benchmark runs at 0.4 req/s.
- **Not every free model suits the `fast` class.** On NVIDIA's endpoint `mistral-large-4` returned empty answers with
  `max_tokens=20` (reasoning used the budget), `glm-5.3-flash` timed out on every call, and several catalog models
  returned `404` for this account. The benchmark uses small non-reasoning Nemotron models, which answer in about
  0.2 s.
- **Free models have no price in LiteLLM**, so their calls record $0.
- **Provider-specific parameters.** Failing over to OpenAI's reasoning model with `temperature=0` was a `400` and a
  failed job. Fixed: the gateway sends `drop_params=True`.
- **Tool calling differs by provider.** Groq's `gpt-oss` models sometimes ignored a required tool call and returned
  `400 Tool choice is required, but model did not call a tool`. That is treated as the caller's error (no failover),
  so Graph RAG retries the chunk with its fallback model.
- **Slow recovery at low traffic.** Probes are 10% of traffic, so with few requests a breaker can take minutes to
  close (5 minutes in the Graph RAG run). A job retried while every breaker is open never reaches a provider but
  still uses an attempt: 3 jobs went `dead` that way and Graph RAG had to resubmit them.
- **All breakers open means an immediate `503`**, even right after providers recover.
- **One slow call can open a breaker.** p95 is taken from the whole window, so with fewer than 20 calls it is the
  slowest one, and the 8 s budget applies to every class although `smart` may run for 90 s. Seen on 2026-12-07:
  one hung `smart` call opened NVIDIA NIM's breaker (`p95 90002ms > 8000ms budget (10 calls)`), which also took
  its healthy `fast` model out of rotation.
- **Latency outages on the `fast` class never trip the breaker.** The hedge answers first and the slow call is
  cancelled; cancelled calls are not counted.

## Open issues

| Priority | Issue | Plan |
|---|---|---|
| P0 | **A worker crash can lose a job.** A job claimed but not yet saved stays `running`. Clean shutdowns are safe. | A lease per job and a reaper that re-queues expired leases. |
| P0 | **Unknown model prices record $0**, so usage totals and run budgets undercount. | Price overrides in config, a metric for unpriced calls, an alert. |
| P0 | **Demo video, and the benchmark at 5 req/s** on paid-tier accounts. | Record during an outage run; `make bench-all RPS=5`. |
| P1 | **Concurrency and Redis failures are tested on fakeredis only.** | Integration tests against a real Redis container. |
| P1 | **One slow call can open a breaker**, and a slow `smart` model takes the provider's `fast` model with it. | A latency budget and health window per class, and a higher minimum before judging p95. |
| P1 | **No per-tenant rate limits.** One tenant can use up the shared provider quota. | A token bucket per tenant, returning `429` with `Retry-After`. |
| P1 | **Admin, chaos and Grafana are protected for local use only.** One shared key over plain HTTP, Grafana admin/admin by default, ports bound to all interfaces. | Bind to `127.0.0.1`, require a non-default password, TLS for admin endpoints. |
| P1 | **Hedging cost is an upper bound.** A cancelled call's real cost is not reported back. | Check provider billing; count a cancelled slow call against the provider. |
| P2 | Breaker recovery at low traffic, and `503` when all breakers are open. | A guaranteed probe per cooldown, no attempt counted when all are open, a last-resort provider. |
| P2 | No streaming. | Stream through the router; fail over only before the first token. |

## References

- [LiteLLM](https://github.com/BerriAI/litellm): its [router reliability docs](https://docs.litellm.ai/docs/proxy/reliability)
  and [Redis circuit breaker post](https://docs.litellm.ai/blog/redis-circuit-breaker)
- Martin Fowler, [Circuit Breaker](https://www.martinfowler.com/bliki/CircuitBreaker.html)
- Dean and Barroso, [The Tail at Scale](https://research.google/pubs/pub40801/) (hedged requests)
- AWS Builders' Library,
  [Timeouts, retries and backoff with jitter](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter)
- Stripe, [Designing robust and predictable APIs with idempotency](https://stripe.com/blog/idempotency)
