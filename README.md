# Self-Healing LLM Gateway

An OpenAI-compatible gateway that sends every LLM call across three providers (NVIDIA NIM, OpenAI and Gemini). It trips a circuit breaker when a provider degrades, reroutes traffic automatically, checks for recovery with half-open probes, and records the cost of every call by tenant and feature.

It serves my [Multi-Agent Research Assistant](https://github.com/HarshaVardhanRobba/Multi-agent-research-assistance) and [Graph RAG](https://github.com/HarshaVardhanRobba/Graph-Rag) projects.

**Measured, not claimed:** [benchmark under a provider outage](#results) · [end-to-end runs with both projects](#end-to-end-with-the-real-projects) · [live tests on real Redis and providers](#verified-against-the-real-stack)
<!-- Demo video (90 s): add the link here once recorded. -->

**Results at a glance** (NVIDIA NIM, the first-choice provider, taken down for 3 of 10 minutes; details below):

| | Single provider | Self-healing gateway |
|---|---|---|
| Availability during a 100%-error outage | 0% | **100%** |
| Availability during a 12 s latency outage | 0% | **100%** |
| p95 latency over the whole run, error / latency outage | 0.3 s / 10.0 s | 1.0 s / 2.4 s |
| Research Assistant run with the first-choice provider broken mid-run † | n/a | **completed**, 28 of 29 calls failed over |
| Graph RAG ingest with every provider broken for 90 s † | n/a | **completed after recovery**, 0 duplicate nodes |

† Measured earlier, when Groq was the first-choice provider; the gateway is unchanged apart from the provider slot.


## Results

Measured with `scripts/chaos_demo.sh` and `scripts/bench_report.py` at 0.4 req/s. The provider accounts are on free tiers (NVIDIA's free endpoint
is reported at about 40 requests per minute), so a much higher rate measures rate limits, not the outage;
detection and recovery scale with traffic, as noted under each table.

10-minute load test at 0.4 req/s (`fast` class), with NVIDIA NIM forced to 100% errors from minute 2 to minute 5.

| Mode | Availability during outage | Overall availability | p95 latency | Time to detect | Time to recover | Hedge overhead |
|---|---|---|---|---|---|---|
| Single provider (`FAILOVER_ENABLED=false`) | 0.0% | 69.6% | 0.3 s | n/a | n/a | n/a |
| **Self-healing gateway** | **100.0%** | **100.0%** | 1.0 s | 30.0 s | 47.7 s | none hedged, no extra spend |

- **p95 trade-off:** p95 during the outage is 1.5 s with the gateway vs 0.1 s without it (overall 1.0 s vs 0.3 s). Until the breaker opens, a request first tries the broken provider and then the next one, so p95 rises. Without failover those requests are fast only because they fail at once.
- **Detection** needs at least 10 calls to the provider in the 60 s window, so at 0.4 req/s it takes about 25 s of traffic; at 5 req/s that is about 2 s.
- **Recovery** needs the 30 s cooldown to end and then 3 successful probes, and probes are only 10% of traffic: at 0.4 req/s that is one probe every 25 s, so about 75 s of probing after the cooldown (and more when a cooldown is still running at the moment the outage clears). At 5 req/s the same takes about 36 s.
- **Hedge overhead:** no request was hedged (every call finished before the 1.5 s hedge delay), so hedging added no cost.

10-minute load test at 0.4 req/s (`fast` class), with NVIDIA NIM forced to 12 s added latency from minute 2 to minute 5.

| Mode | Availability during outage | Overall availability | p95 latency | Time to detect | Time to recover | Hedge overhead |
|---|---|---|---|---|---|---|
| Single provider (`FAILOVER_ENABLED=false`) | 0.0% | 70.0% | 10.0 s | n/a | n/a | n/a |
| **Self-healing gateway** | **100.0%** | **100.0%** | 2.4 s | n/a | n/a | 30.4% hedged; spend not measurable (free provider) |

- **p95 trade-off:** p95 during the outage is 2.6 s with the gateway vs 10.0 s without it (overall 2.4 s vs 10.0 s). Without failover every request waits for the class timeout and then fails. With the gateway the hedge answers from another provider after 1.5 s, so p95 is the hedge delay plus one call.
- **Detection:** the breaker did not open. On the `fast` class the hedge answers after 1.5 s and the slow call is cancelled, and cancelled calls are not counted against the provider, so its latency never reaches the breaker. Availability holds because every request is hedged.
- **Hedge overhead:** 73 of 240 requests (30.4%) fired a hedge. A hedge calls a second provider and cancels the slower call, so a hedged request is billed twice when both providers charge. Here the cancelled call went to NVIDIA NIM, a free provider that LiteLLM has no price for (recorded as $0), so the extra spend cannot be measured. On a paid provider it would be up to 30.4% of `fast` spend. The visible cost is latency: each hedged request waits the 1.5 s hedge delay.

10-minute load test at 0.4 req/s (`fast` class), with OpenAI and Gemini forced to 100% errors from minute 2 to minute 5.

| Mode | Availability during outage | Overall availability | p95 latency | Time to detect | Time to recover | Hedge overhead |
|---|---|---|---|---|---|---|
| **Self-healing gateway** | **100.0%** | **100.0%** | 0.4 s | n/a | n/a | none hedged, no extra spend |

- **Detection:** the broken providers were only backups and received almost no traffic, so their breakers had nothing to judge. Callers were unaffected.
- **Hedge overhead:** no request was hedged (every call finished before the 1.5 s hedge delay), so hedging added no cost.

Reproduce: `bash scripts/chaos_demo.sh [--variant latency] [--failover false] [--rps 0.4]`, then `python scripts/bench_report.py bench/*/ --update-readme --rps <rate>`.

### End-to-end with the real projects

Both runs were measured earlier, when Groq was the first-choice provider (the gateway has not changed apart from
the provider slot, now NVIDIA NIM).

**Research Assistant, Groq broken mid-run** (`scripts/e2e_research.py`): the run still completed, in 48 s.
The planner was served by Groq. After the break, Groq's breaker opened within 9 s, and the researcher
(24 calls), supervisor (3) and writer (1) were all served by OpenAI: 29 gateway calls, 28 failovers,
$0.028 for the run. The dashboard's cost-by-feature panel shows planner, researcher, supervisor and
writer separately.

**Graph RAG, every provider broken during an ingestion** (`scripts/e2e_ingest.py`): all three providers
failed for 90 s from the start of the ingest. The 5 extraction jobs piled up in the queue (depth 5) and
drained once providers recovered; the ingest finished with all 5 chunks extracted. Running the same
ingest again extracted nothing and left every node count unchanged (Author 131, Chunk 52, Method 46,
Paper 32, ...), with 0 nodes sharing an id and one job per Idempotency-Key (9 jobs, 9 keys).

<!--
## Screenshots

Add the PNGs under docs/screenshots/, then remove this comment wrapper.

![Grafana during an NVIDIA NIM outage: circuit state turns red, traffic reroutes, availability stays at 100%](docs/screenshots/dashboard-outage.png)
![Breaker recovery: half-open probes, then closed](docs/screenshots/dashboard-recovery.png)
![scripts/check_stack.sh: every service PASS](docs/screenshots/check-stack.png)
![Research Assistant run finishing through a provider outage (scripts/e2e_research.py)](docs/screenshots/e2e-research.png)
-->

## Architecture

```
Project 2: Research Assistant ─┐            ┌── NVIDIA NIM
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
| Graph RAG: entity-resolution judge | interactive | configurable (`RESOLVE_JUDGE_CLASS`) | `entity-resolution` |
| Graph RAG: query router, chit-chat | interactive | `fast` | `query-router`, `chitchat` |
| Graph RAG: graph query planner | interactive | `fast` | `graph-plan` |
| Graph RAG: answer generation | interactive | `smart` | `answer` |

Each client points its base URL at the gateway (`http://gateway:8000/v1` over the shared `llm-net`
Docker network) and sends its own tenant key. Clients name a request class instead of a model, and send
`X-Feature` and `X-Run-Id` so spend is attributed per agent and per run. Graph RAG's extraction became
gateway jobs with one `Idempotency-Key` per chunk, and the Research Assistant reads its run's spend back
from `GET /v1/usage/{run_id}` to enforce its dollar budget.

## Design decisions

- **Request classes instead of model names.** Clients send `model: "fast" | "smart" | "bulk"`. Each class has its own provider preference list, timeout and hedging policy, so a cheap classification call and a long generation don't fail over the same way.
- **The tenant comes from the API key, not a header.** `X-Feature` and `X-Request-Id` are required, so all spend can be attributed.
- **Error taxonomy.** Only `rate_limit`, `timeout`, `server_error`, `connection` and `auth` count against a provider's health. `bad_request` and `context_window` are the caller's fault, return 400, and never trigger failover.
- **Circuit breaker per provider, stored in Redis.** It opens when the error rate is 50% or more, or p95 is over 8s (with at least 10 calls in a 60s window). After 30s it goes half-open, and 10% of traffic is sent as probes. 3 successes close it, and 1 failure reopens it.
- **Hedged requests** (`fast` class only): a second provider is called after 1.5s, the first success wins, and the slower call is cancelled.
- **Idempotency keys** are required on jobs and honoured on chat calls, so a retry never duplicates work.
- **Built on [LiteLLM](https://github.com/BerriAI/litellm).** The LiteLLM SDK handles provider normalization and cost calculation. This project adds what LiteLLM's Router doesn't do: half-open probing (LiteLLM uses a timed cooldown), preference lists per request class, hedging, and a queue for deferrable work.

## What didn't work

Found while evaluating against real providers and the two client projects:

- **Groq reports a different model name than the one we send**, so LiteLLM's price lookup failed and Groq
  calls were recorded at $0. Fixed: the gateway prices by the model it sent.
- **Free tiers shaped the benchmark.** Groq allows 30 requests a minute and 1,000 a day, enough for one benchmark
  set a day. A Cohere trial key allows 20 calls a minute and 1,000 a month, and a 0.4 req/s run was rate-limited
  within a minute. A Mistral account with no API plan answered every call with `402`. NVIDIA NIM's free endpoint
  worked. 5 req/s is 300 requests a minute, above every free tier, so the benchmark runs at 0.4 req/s.
- **Not every free model suits the `fast` class.** On NVIDIA's endpoint `mistral-large-4` returned empty answers with
  `max_tokens=20` (reasoning used the budget), `glm-5.3-flash` timed out on every call, and several catalog models
  returned 404 for this account. The benchmark uses small non-reasoning Nemotron models, which answer in about 0.2 s.
- **Free models have no price in LiteLLM**, so their calls record $0. Spend and hedge-cost figures cannot be
  measured for them.
- **Provider-specific parameters.** Failing over to OpenAI's reasoning model with `temperature=0` was a
  `400` and a failed job. Fixed: the gateway sends `drop_params=True`, so LiteLLM drops what a model rejects.
- **Tool calling differs by provider.** Groq's `gpt-oss` models sometimes ignore a required tool call and return
  `400 Tool choice is required, but model did not call a tool`. That is treated as the caller's error (no
  failover), so Graph RAG retries the chunk with its fallback model. Reasoning models also return an empty
  answer when `max_tokens` is tiny, because the budget is spent on reasoning first.
- **Slow recovery at low traffic.** Half-open probes are 10% of traffic, so with only a few requests a breaker
  can take minutes to close after the provider is back (5 min in the Graph RAG demo). A job retried while every
  breaker is open never reaches a provider, yet uses up an attempt: 3 jobs went `dead` that way and Graph RAG
  had to resubmit them.
- **All breakers open means an immediate 503**, even right after providers recover.
- **Latency outages on the `fast` class never trip the breaker.** The hedge answers after 1.5 s and the slow
  call is cancelled; cancelled calls are not counted, so 30% of requests paid for a hedge for the whole outage.

## Production safety

What protects callers and data today. Each item is in the code and covered by tests or the live runs above.

**Failure isolation**
- A circuit breaker per provider, shared through Redis by every gateway and worker process: it opens on a 50%
  error rate or p95 over 8 s (at least 10 calls in 60 s) and probes before closing again.
- Every call has a timeout per request class (`fast` 10 s, `smart` 90 s, `bulk` 120 s), and a provider that
  already failed is never retried within the same request.
- Only provider-side failures fail over. Caller errors (`bad_request`, `context_window`) return 400 at once, so
  a bad request is not sent to three providers.
- When every provider is down the gateway answers immediately with `503` and `Retry-After: 10` instead of
  holding connections open.

**Degrading safely when Redis fails**
- Health recording, breaker checks, usage totals and chat idempotency all fail open: a Redis error is logged and
  the request is still served, with breakers treated as closed. The job queue needs Redis.

**No duplicate work or double charges**
- Jobs require an `Idempotency-Key` (kept 7 days); a resubmit returns the existing job.
- Chat accepts one: a repeat is replayed, a repeat while the first is still running gets `409`, and the same key
  with a different body gets `422`. Pending keys expire after the class timeout x 3, so a crash can't lock a key.
- Workers claim a job with an atomic `ZREM`, so two workers never run the same job. On shutdown they finish
  running jobs for up to 30 s and re-queue the rest without counting an attempt.

**Cost control**
- Every call is costed and attributed to tenant, feature and run. Clients enforce budgets from
  `GET /v1/usage/{run_id}` (the Research Assistant stops a run at its dollar cap).
- A model with no known price is logged (`no price for model ...`) instead of failing the call.

**Access and tenancy**
- The tenant comes only from the API key, never from a header; jobs and usage are scoped to the caller's tenant
  (another tenant's job is a 404).
- `/admin/*` (breakers, chaos) needs `X-Admin-Key`, compared in constant time, and is disabled entirely when
  `ADMIN_KEY` is empty. Chaos settings are validated and can expire on their own.

**Operations**
- Containers run as a non-root user, with healthchecks and `restart: unless-stopped`; Redis persists with AOF.
- Prometheus metrics and the Grafana dashboard show availability, breaker state, failovers, latency, cost and
  queue depth; breaker transitions, hedges and chaos changes are logged.

**Not production-ready yet:** worker job leases, unknown-price alerts, per-tenant rate limits, TLS and a
hardened default configuration (see the table below). As shipped, the stack is meant for one trusted machine.

## Open issues

| Priority | Issue | Plan |
|---|---|---|
| P0 | **A worker crash can lose a job.** A job claimed (removed from the queue) but not yet saved stays `running` forever. Clean shutdowns are safe: running jobs are re-queued. | Processing set with a lease per job, plus a reaper that re-queues expired leases. |
| P0 | **Unknown model prices record $0.** If LiteLLM has no price for a model (logged once as `no price for model ...`), usage totals and run budgets undercount. | Price overrides in config, a metric for unpriced calls, and an alert. |
| P0 | **Demo video, and the benchmark at 5 req/s** on paid-tier accounts. | Record during a gateway outage run; `make bench-all RPS=5`. |
| P1 | **Concurrency and Redis failures are tested on fakeredis only.** Real Redis is exercised by the live runs below, but not by automated tests. | Integration tests against a real Redis container: concurrent claims, Redis restarts, network errors. |
| P1 | **No per-tenant rate limits.** One tenant can use up the shared provider quota. | A token bucket per tenant in Redis, returning `429` with `Retry-After`. |
| P1 | **Admin, chaos and Grafana are protected for local use only.** One shared `X-Admin-Key` over plain HTTP; Grafana defaults to admin/admin; ports bind to all interfaces. | Bind to `127.0.0.1` by default, require a non-default Grafana password, put admin endpoints behind TLS. |
| P1 | **Hedging cost is an upper bound.** A cancelled hedge's real cost is not reported back. | Measure provider-side billing for cancelled calls; count a cancelled slow call against the provider. |
| P2 | Breaker recovery at low traffic, all-open 503s (see above). | A guaranteed probe per cooldown; don't count "all breakers open" as a job attempt; a last-resort provider. |
| P2 | No streaming. | Stream through the router; fail over only before the first token. |

## Quick start

**You need:** Git, Docker with Compose v2 (Docker Desktop on Windows and macOS), and API keys for NVIDIA NIM,
OpenAI and Gemini. Python 3.13 is only needed to run the tests and the benchmark scripts on the host.

Repository: https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway

### Linux and macOS

```bash
git clone https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway.git
cd Self-healing-LLM-gateway
cp .env.example .env          # then fill in provider keys, model names, GATEWAY_KEYS and ADMIN_KEY
make up                       # creates the llm-net network once, builds and starts all five services
make check                    # PASS/FAIL for every service
```

Send a request (use a key from `GATEWAY_KEYS`):

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <tenant-key>" \
  -H "X-Feature: smoke-test" -H "X-Request-Id: $(uuidgen)" \
  -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 200}'
```

Python environment for tests and scripts:

```bash
python3.13 -m venv .venv
.venv/bin/pip install -r requirements.txt
make test
```

`make help` lists the other targets (`logs`, `ps`, `smoke`, `bench`, `reset`, ...).

### Windows (PowerShell)

```powershell
git clone https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway.git
cd Self-healing-LLM-gateway
Copy-Item .env.example .env   # then edit .env: provider keys, model names, GATEWAY_KEYS and ADMIN_KEY
docker network create llm-net # once per machine
docker compose up -d --build  # builds and starts all five services
bash scripts/check_stack.sh   # PASS/FAIL for every service (bash comes with Git for Windows)
```

Send a request (use a key from `GATEWAY_KEYS`):

```powershell
$headers = @{
  "Authorization" = "Bearer <tenant-key>"
  "X-Feature"     = "smoke-test"
  "X-Request-Id"  = [guid]::NewGuid().ToString()
}
$body = '{"model": "fast", "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 200}'
Invoke-RestMethod -Method Post -Uri http://localhost:8000/v1/chat/completions `
  -Headers $headers -ContentType "application/json" -Body $body
```

Python environment for tests and scripts:

```powershell
py -3.13 -m venv .venv
.venv\Scripts\pip install -r requirements.txt
.venv\Scripts\python -m pytest
```

The `.sh` scripts and the Makefile need a POSIX shell: run them from **Git Bash**. For `make`, install it
once with `winget install ezwinports.make` (or `choco install make`); without it, use the `docker compose`
and `bash scripts/...` commands shown here.

### Then

| Service | URL |
|---|---|
| Gateway API docs | http://localhost:8000/docs |
| Grafana dashboard | http://localhost:3000/d/llm-gateway (login `GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD`, admin/admin by default) |
| Prometheus | http://localhost:9090 |

`fast` uses reasoning models on some providers, so keep `max_tokens` at a few hundred: with a tiny budget the
answer can come back empty.

**Client projects.** Only the `gateway` service joins the external `llm-net` network (Redis, worker, Prometheus
and Grafana stay private). A client's API container joins `llm-net` too and calls `http://gateway:8000/v1`; on
the host it uses `http://localhost:8000/v1`. Each client sends its own tenant key from `GATEWAY_KEYS` as
`Authorization: Bearer <key>`.

**Reproduce the benchmark** (about 11 minutes per run; Linux/macOS terminal, or Git Bash on Windows):

```bash
make bench-all RPS=0.4        # errors and latency outages, baseline and gateway; then fills the README table
# one run:   bash scripts/chaos_demo.sh --variant errors --failover true --rps 0.4
# load only: make loadtest     (5 req/s for 10 minutes; prints availability and p95)
```

## Deployment

The stack runs on one machine with Docker Compose. There is no cloud deployment.

| Service | Image | Host port | State |
|---|---|---|---|
| `gateway` | built from `Dockerfile` (non-root) | 8000 | stateless; also joins the external `llm-net` network |
| `worker` | same image, `python -m gateway.worker` | none (metrics on 9101 inside the network) | stateless |
| `redis` | `redis:7-alpine`, AOF persistence | 6380 | volume `redis-data`: breakers, health windows, jobs, idempotency keys, usage |
| `prometheus` | `prom/prometheus` | 9090 | volume `prometheus-data` |
| `grafana` | `grafana/grafana`, provisioned datasource and dashboard | 3000 | volume `grafana-data` |

- **Start / update:** `make up`, or without make: `docker network create llm-net` (once) and
  `docker compose up -d --build`. Every
  service has `restart: unless-stopped`, and gateway/worker wait for a healthy Redis, Grafana for Prometheus.
- **Check:** `make check` (or `bash scripts/check_stack.sh`) prints PASS/FAIL for the gateway, metrics, Redis, both Prometheus targets, Grafana and
  the dashboard.
- **Configuration** comes from `.env` (see [Configuration](#configuration)). `.env` is read when a container is
  created, so after editing it run `docker compose up -d --force-recreate gateway worker` (a plain restart keeps
  the old values).
- **Client projects** run their own Compose stacks. Only the service that calls the LLM joins `llm-net`, and uses
  `GATEWAY_URL=http://gateway:8000/v1`; on the host the URL is `http://localhost:8000/v1`.
- **One uvicorn process.** Prometheus counters live in process memory; more than one worker process would need
  `prometheus_client` multiprocess mode.
- **Baseline mode** for benchmarks: `FAILOVER_ENABLED=false docker compose up -d gateway worker`.
- **Stop:** `make down` (`docker compose down`) keeps the data. `make reset` (`docker compose down -v`) deletes
  every volume; `make reset` asks for confirmation first.
- **Local use only, as configured.** Ports bind to all interfaces and Grafana defaults to admin/admin. On a
  shared network, set `GRAFANA_ADMIN_PASSWORD`, bind ports to `127.0.0.1` in `docker-compose.yml`, and keep
  `ADMIN_KEY` secret (the `/admin` endpoints are disabled when it is empty).

## Testing

```bash
make test                            # Linux/macOS (or: .venv/bin/python -m pytest)
```

```powershell
.venv\Scripts\python -m pytest       # Windows
```

192 tests, about 15 s; no API keys or running services needed.

The unit tests use fakeredis and fake providers, so they make no network calls. They cover:

| Area | Tests |
|---|---|
| Error classification and failover rules | `test_classify.py`, `test_router.py` |
| Every circuit-breaker transition, half-open probing, restart survival | `test_breaker.py` |
| Hedged requests: timing, cancellation, no leaked tasks | `test_hedging.py` |
| Health windows (error rate, p50/p95/p99) and Prometheus metrics | `test_health.py`, `test_metrics.py` |
| Provider calls, cost lookup, `drop_params` | `test_call_provider.py` |
| Jobs API, idempotent chat (409 / 422 / replay), worker retries, backoff, usage | `test_jobs_api.py`, `test_idempotency.py`, `test_worker.py`, `test_backoff.py`, `test_usage.py` |
| Fault injection and the admin API | `test_chaos.py` |
| OpenAI-compatible request and error contract | `test_api_contract.py` |

### Verified against the real stack

These runs used the real Redis, worker and providers (not fakes):

| What | Result |
|---|---|
| Breaker cycle with a wrong key for the first provider † | Opened after 10 `auth` failures; half-open after 30 s; closed after 3 successful probes. All 45 client requests returned 200, served by OpenAI while Groq was out. |
| Breaker state across a gateway restart | The breaker stayed open after the gateway container was recreated (state lives in Redis). |
| Job retries with every provider failing | A real worker retried 8 times with full-jitter delays (1.7, 0.7, 12.7, 30.7, 35.4, 78.3, 105.8 s), then marked the job `dead`. |
| Idempotency | Resubmitting a job returned the same `job_id` (200, `duplicate: true`); a repeated chat call was replayed with an identical body; reusing the key with a different body returned 422. |
| Graph RAG ingest, every provider broken † | Queue depth rose to 5 and drained after recovery; a re-run changed nothing; 0 duplicate nodes. |
| Research Assistant run, first provider broken mid-run † | Completed in 48 s; 28 of 29 calls failed over to OpenAI. |
| Outage benchmarks | Five 10-minute runs on NVIDIA NIM, OpenAI and Gemini; see [Results](#results). |

† Run earlier, when Groq was the first-choice provider.

Commands to repeat them against the running stack (Linux/macOS terminal, or Git Bash on Windows; the
Python scripts use the project's `.venv`):

```bash
make check                                  # every service PASS/FAIL
make smoke                                  # one request per class, plus error cases
bash scripts/chaos.sh break nvidia_nim 180  # 100% errors on NVIDIA NIM for 3 minutes; then: status | clear all
make bench-all RPS=0.4                      # the benchmark behind the Results table
python scripts/e2e_research.py --provider nvidia_nim   # Research Assistant run with NVIDIA NIM broken halfway
python scripts/e2e_ingest.py --query '...'  # Graph RAG ingest with every provider broken
```

## Documentation

### API

Client endpoints need `Authorization: Bearer <tenant-key>`, `X-Feature` and `X-Request-Id` (`X-Run-Id` optional).
Admin endpoints need `X-Admin-Key`. Errors use the OpenAI error shape. Interactive docs: http://localhost:8000/docs.

| Method | Path | Purpose |
|---|---|---|
| POST | `/v1/chat/completions` | Chat completion (OpenAI format); optional `Idempotency-Key` |
| POST | `/v1/jobs` | Queue deferrable work (`Idempotency-Key` required); 202, or 200 for a duplicate key |
| GET | `/v1/jobs/{id}` | Job status and result (only the caller's own jobs) |
| GET | `/v1/jobs?status=&limit=` | The caller's jobs, newest first |
| GET | `/v1/usage/{run_id}` | Cost, calls, interactive/job calls and failovers for one run |
| GET | `/healthz` | Liveness and Redis reachability |
| GET | `/health/providers` | Per-provider health window (error rate, p50/p95/p99) |
| GET | `/metrics` | Prometheus metrics |
| GET | `/admin/breakers` | Breaker state per provider |
| POST | `/admin/breakers/{provider}/reset` | Force a breaker closed |
| GET / POST / DELETE | `/admin/chaos`, `/admin/chaos/{provider}` | Show, inject or clear faults |

### Configuration

Set in `.env` (copy `.env.example`):

| Variable | Purpose |
|---|---|
| `NVIDIA_NIM_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | Provider keys (NVIDIA's free endpoint: build.nvidia.com) |
| `<PROVIDER>_FAST_MODEL`, `<PROVIDER>_SMART_MODEL` | The real model behind each request class, per provider (`NVIDIA_NIM_FAST_MODEL=nvidia/nemotron-3.5-bolt-e4b`, `NVIDIA_NIM_SMART_MODEL=nvidia/nemotron-3-ultra-550b-a55b`) |
| `GATEWAY_KEYS` | Tenants, as `tenant:key,tenant:key` (`research-assistant`, `graph-rag`, `loadtest`) |
| `ADMIN_KEY` | Secret for `/admin/*`; admin endpoints are disabled when empty |
| `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD` | Grafana login (admin/admin by default) |
| `REDIS_URL` | Redis for running the gateway on the host; Compose sets it inside containers |
| `FAILOVER_ENABLED` | `false` = single-provider baseline (benchmarks only) |

Request classes (provider order, timeout, hedging), breaker thresholds and worker/backoff settings are in
[`gateway/config.py`](gateway/config.py).

### Code map

| Path | What it does |
|---|---|
| `gateway/main.py` | HTTP API: chat, jobs, usage, health, metrics, admin |
| `gateway/router.py` | Provider order per class, breaker skipping, failover, hedged requests |
| `gateway/breaker.py`, `gateway/health.py` | Circuit breaker and sliding health window, both in Redis |
| `gateway/providers.py`, `gateway/outcomes.py` | One provider call through LiteLLM, outcome classification, cost |
| `gateway/jobs.py`, `gateway/worker.py` | Job storage and the background worker (retries with full-jitter backoff) |
| `gateway/idempotency.py`, `gateway/usage.py` | Idempotent chat, per-run usage totals |
| `gateway/chaos.py`, `gateway/metrics.py` | Fault injection, Prometheus metrics |
| `ops/` | Prometheus config, Grafana datasource and dashboard |
| `scripts/` | Smoke test, stack check, chaos CLI, load generator, benchmark and end-to-end demos |

## Tech stack

Python 3.13.5 · FastAPI · LiteLLM · Redis · Prometheus · Grafana · Docker Compose

## References

- [LiteLLM](https://github.com/BerriAI/litellm): its [router reliability docs](https://docs.litellm.ai/docs/proxy/reliability) and [Redis circuit breaker post](https://docs.litellm.ai/blog/redis-circuit-breaker)
- Martin Fowler, [Circuit Breaker](https://www.martinfowler.com/bliki/CircuitBreaker.html)
- Dean & Barroso, [The Tail at Scale](https://research.google/pubs/pub40801/) (hedged requests)
- AWS Builders' Library, [Timeouts, retries and backoff with jitter](https://builder.aws.com/content/3EumjoZascWd1oZiEgL8ORlv3qE/timeouts-retries-and-backoff-with-jitter)
- Stripe, [Designing robust and predictable APIs with idempotency](https://stripe.com/blog/idempotency)
