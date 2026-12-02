# Self-Healing LLM Gateway

An OpenAI-compatible gateway that sends every LLM call across three providers (Groq, OpenAI and Gemini). It trips a circuit breaker when a provider degrades, reroutes traffic automatically, checks for recovery with half-open probes, and records the cost of every call by tenant and feature.

It serves my [Multi-Agent Research Assistant](<link-to-project-2>) and [Graph RAG](<link-to-project-1>) projects.

> **Demo (90s):** <link to video>: a healthy provider is degraded live, then the breaker trips, traffic reroutes, and the breaker closes again on recovery.

## Results

10-minute load test at 5 req/s, with Groq forced to 100% errors from minute 2 to minute 5.

| Mode | Availability during outage | Overall availability | p95 latency | Time to detect | Time to recover |
|---|---|---|---|---|---|
| Single provider (`FAILOVER_ENABLED=false`) | _x%_ | _x%_ | _x s_ | n/a | n/a |
| **Self-healing gateway** | **_x%_** | **_x%_** | _x s_ | _x s_ | _x s_ |

Hedging overhead on the `fast` class: _x%_ of requests hedged, _x%_ extra spend.

<!-- Screenshot of the Grafana dashboard during the outage -->

## Architecture

```
Project 2: Research Assistant ─┐            ┌── Groq
Project 1: Graph RAG ──────────┼─► Gateway ─┼── OpenAI       (via LiteLLM)
Load generator ────────────────┘   FastAPI  └── Gemini
                                     │
                        Redis: health windows, circuit breakers,
                               job queue, idempotency keys, usage
                                     │
                     Worker (deferrable jobs, backoff + jitter)
                                     │
                     Prometheus  ──►  Grafana dashboard
```

**Interactive path:** `POST /v1/chat/completions` picks the next provider whose breaker is closed, using the request class's preference list. It fails over on provider errors and fails fast with a 503 if every provider is down.

**Deferrable path:** `POST /v1/jobs` (needs an `Idempotency-Key`) queues the job in Redis. A worker runs it through the same router and retries with exponential backoff and jitter until providers recover.

## How the other projects use it

| Client | Traffic | Request class | Feature header |
|---|---|---|---|
| Research Assistant: planner, writer | interactive | `smart` | `planner`, `writer` |
| Research Assistant: researcher, supervisor | interactive | `fast` | `researcher`, `supervisor` |
| Graph RAG: entity extraction | deferrable (`/v1/jobs`) | `bulk` | `kg-extraction` |
| Graph RAG: query router | interactive | `fast` | `query-router` |
| Graph RAG: answer generation | interactive | `smart` | `answer` |

The only change in each client was its base URL and API key.

## Design decisions

- **Request classes instead of model names.** Clients send `model: "fast" | "smart" | "bulk"`. Each class has its own provider preference list, timeout and hedging policy, so a cheap classification call and a long generation don't fail over the same way.
- **The tenant comes from the API key, not a header.** `X-Feature` and `X-Request-Id` are required, so all spend can be attributed.
- **Error taxonomy.** Only `rate_limit`, `timeout`, `server_error`, `connection` and `auth` count against a provider's health. `bad_request` and `context_window` are the caller's fault, return 400, and never trigger failover.
- **Circuit breaker per provider, stored in Redis.** It opens when the error rate is 50% or more, or p95 is over 8s (with at least 10 calls in a 60s window). After 30s it goes half-open, and 10% of traffic is sent as probes. 3 successes close it, and 1 failure reopens it.
- **Hedged requests** (`fast` class only): a second provider is called after 1.5s, the first success wins, and the slower call is cancelled.
- **Idempotency keys** are required on jobs and honoured on chat calls, so a retry never duplicates work.
- **Built on [LiteLLM](https://github.com/BerriAI/litellm).** The LiteLLM SDK handles provider normalization and cost calculation. This project adds what LiteLLM's Router doesn't do: half-open probing (LiteLLM uses a timed cooldown), preference lists per request class, hedging, and a queue for deferrable work.

## What didn't work / known gaps

- _Fill in honestly as you build. Some examples:_
- If the worker crashes after claiming a job but before finishing it, the job is lost. The fix is a processing set with a lease and a reaper.
- Tool-calling and JSON output behave differently across providers. _(Describe what broke and how you handled it.)_
- Models missing from LiteLLM's price map record $0 cost.
- No streaming support yet.

## Quick start

**Requirements:** Python 3.13.5, Docker with Compose v2, and API keys for Groq, OpenAI and Gemini.

```bash
git clone <your-repo-url> && cd llm-gateway
cp .env.example .env    # fill in provider keys, model names, GATEWAY_KEYS and ADMIN_KEY
docker network create llm-net   # once per machine; `make up` creates it if missing
make up                 # build and start redis, gateway, worker, prometheus, grafana
make check              # PASS/FAIL for every service
```

Then open the dashboard: http://localhost:3000/d/llm-gateway (Dashboards -> LLM Gateway ->
Self-Healing LLM Gateway; login from `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD`, default admin/admin).

No `make`? Use `docker compose up -d --build` and `bash scripts/check_stack.sh`. On Windows,
`winget install ezwinports.make` (or `choco install make`) adds it; run the targets from Git Bash.
`make help` lists the rest (`logs`, `ps`, `test`, `smoke`, `reset`, ...).

**Client projects.** Only the `gateway` service joins the external `llm-net` network (Redis,
worker, Prometheus and Grafana stay private). A client's API container joins `llm-net` too and
calls `http://gateway:8000/v1`; on the host it uses `http://localhost:8000/v1`. Each client sends
its own tenant key from `GATEWAY_KEYS` as `Authorization: Bearer <key>`.

| Service | URL |
|---|---|
| Gateway API docs | http://localhost:8000/docs |
| Prometheus | http://localhost:9090 |
| Grafana | http://localhost:3000 |

**Send a request** (with any OpenAI client, or curl):

```bash
curl localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <tenant-key>" \
  -H "X-Feature: smoke-test" -H "X-Request-Id: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 20}'
```

**Reproduce the benchmark:**

```bash
python scripts/loadgen.py --rps 5 --seconds 600 &   # traffic
./scripts/chaos_demo.sh                             # outage at 2 min, recovery at 5 min
```

## API

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat/completions` | Interactive chat completion (OpenAI format) |
| POST | `/v1/jobs` | Submit deferrable work (`Idempotency-Key` required) |
| GET | `/v1/jobs/{id}` | Job status and result |
| GET | `/v1/usage/{run_id}` | Cost and call count for one run |
| GET | `/health/providers` | Per-provider health snapshot (error rate, p50/p95/p99) |
| GET | `/metrics` | Prometheus metrics |
| POST / DELETE | `/admin/chaos/{provider}` | Inject or clear faults (`X-Admin-Key` required) |

## Tests

```bash
pytest
```

The tests cover error classification, every circuit breaker transition (using fakeredis), and backoff bounds.

## Tech stack

Python 3.13.5 · FastAPI · LiteLLM · Redis · Prometheus · Grafana · Docker Compose

## References

- [LiteLLM](https://github.com/BerriAI/litellm): its [router reliability docs](https://docs.litellm.ai/docs/proxy/reliability) and [Redis circuit breaker post](https://docs.litellm.ai/blog/redis-circuit-breaker)
- Martin Fowler, [Circuit Breaker](https://www.martinfowler.com/bliki/CircuitBreaker.html)
- Dean & Barroso, [The Tail at Scale](https://research.google/pubs/pub40801/) (hedged requests)
- AWS Builders' Library, [Timeouts, retries and backoff with jitter](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter)
- Stripe, [Designing robust and predictable APIs with idempotency](https://stripe.com/blog/idempotency)
