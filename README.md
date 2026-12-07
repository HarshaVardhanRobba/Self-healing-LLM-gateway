<div align="center">

<h1>Self-Healing LLM Gateway</h1>

<p><strong>When a model provider goes down, callers keep getting answers: 100% availability instead of 0% during a forced 3-minute outage.</strong></p>

<p>An OpenAI-compatible gateway that routes every call across three providers, cuts off the broken one, and tests it before letting it back in.</p>

<p>
  <a href="#overview">Overview</a> ·
  <a href="#the-problem">Problem</a> ·
  <a href="#how-it-solves-it">Solution</a> ·
  <a href="#before-and-after">Before and after</a> ·
  <a href="#setup-info">Setup</a> ·
  <a href="#learn-more">Docs</a>
</p>

<p>
  <a href="docs/RESULTS.md"><strong>Results</strong></a> ·
  <a href="docs/ARCHITECTURE.md"><strong>Architecture</strong></a> ·
  <a href="docs/SETUP.md"><strong>Setup</strong></a> ·
  <a href="docs/API.md"><strong>API</strong></a> ·
  <a href="docs/TESTING.md"><strong>Testing</strong></a> ·
  <a href="docs/ECOSYSTEM.md"><strong>Connected projects</strong></a>
</p>

<p>
  <img alt="Python 3.13" src="https://img.shields.io/badge/Python-3.13-3776AB"/>
  <img alt="FastAPI" src="https://img.shields.io/badge/FastAPI-API-009688"/>
  <img alt="LiteLLM" src="https://img.shields.io/badge/LiteLLM-providers-1C3C3C"/>
  <img alt="Redis" src="https://img.shields.io/badge/Redis-state-DC382D"/>
  <img alt="Prometheus and Grafana" src="https://img.shields.io/badge/Prometheus%20%2F%20Grafana-metrics-F46800"/>
  <img alt="Tests" src="https://img.shields.io/badge/tests-192%20passed-34D058"/>
  <a href="LICENSE"><img alt="License: MIT" src="https://img.shields.io/badge/license-MIT-blue"/></a>
</p>

</div>

> **In one line:** your app asks for `fast`, `smart` or `bulk`, the gateway picks the first healthy provider for that
> class, fails over if the call breaks, and records what the call cost and who made it.

> **Demo video coming soon:** a provider is broken live, the breaker trips, traffic reroutes, and the breaker closes
> again on recovery.

<!-- [![90-second demo](docs/screenshots/demo-thumbnail.png)](https://www.youtube.com/watch?v=VIDEO_ID) -->

---

## Overview

**Self-Healing LLM Gateway** sits between your applications and three model providers (NVIDIA NIM, OpenAI and Gemini,
through LiteLLM). Applications use an ordinary OpenAI client and change only the base URL and the key. They name a
request class instead of a model, so providers and models can change without touching a single caller.

It is built around the things a plain SDK call does not give you:

| What | Why it matters |
|---|---|
| **Circuit breakers** | a provider that is failing or slow is taken out of rotation, then probed before it comes back |
| **Failover by request class** | `fast`, `smart` and `bulk` each have their own provider order, timeout and hedging rule |
| **Cost attribution** | every call is recorded by tenant, feature and run, so spend has an owner |
| **A queue for work that can wait** | deferrable jobs are retried with backoff until providers recover, without duplicates |

### Highlights

<table>
  <tr>
    <td width="50%"><strong>Stays up</strong><br />With the first-choice provider forced to 100% errors for 3 minutes, availability during the outage was <strong>100%</strong>, against 0% with a single provider.</td>
    <td width="50%"><strong>Handles slowness too</strong><br />With 12 s of added latency, p95 over the run was <strong>2.4 s</strong>, against 10.0 s with a single provider.</td>
  </tr>
  <tr>
    <td><strong>Heals itself</strong><br />The breaker opened <strong>30.0 s</strong> after the first error and closed <strong>47.7 s</strong> after the outage was cleared, at 0.4 requests per second.</td>
    <td><strong>Hedged requests</strong><br />A <code>fast</code> call that has not answered in 1.5 s is raced against a backup. In the latency run <strong>30.4%</strong> of requests were hedged.</td>
  </tr>
  <tr>
    <td><strong>Knows who spent what</strong><br /><code>GET /v1/usage/{run_id}</code> returns one run's cost and calls. A research run broken mid-way showed 29 calls and $0.028 (measured when Groq was first choice).</td>
    <td><strong>No duplicate work</strong><br />Idempotency keys on jobs and chat. A repeated Graph RAG ingest left <strong>0</strong> duplicate nodes (measured when Groq was first choice).</td>
  </tr>
  <tr>
    <td><strong>Observable</strong><br />Prometheus metrics and a provisioned Grafana dashboard: availability, breaker state, failovers, latency, cost and queue depth.</td>
    <td><strong>Tested</strong><br /><strong>192</strong> offline tests, a runtime fault-injection API, and five 10-minute outage benchmarks.</td>
  </tr>
</table>

---

## The problem

An application that calls one model provider directly depends on that provider completely:

| Problem | What actually happens |
|---|---|
| **A provider outage takes every caller down** | With a single provider, none of the requests during a 3-minute forced outage succeeded. |
| **No cost attribution** | The bill shows one total. Nothing says which application, feature or run spent it. |
| **Retries duplicate side effects** | A client that retries after a timeout can run, and pay for, the same work twice. |
| **A breaker that never heals** | Cutting a provider off is easy. Without a safe way back it stays off, or floods a service that is still broken. |
| **Failover nobody has tested** | The fallback path runs for the first time during a real outage. |

> **Image coming soon:** one provider fails and every caller fails with it.

<!-- ![The problem](docs/screenshots/problem.png) -->

---

## How it solves it

```mermaid
flowchart LR
    C[Client apps] -->|fast / smart / bulk| G[Gateway API]
    G --> R[Router]
    R --> B{Circuit breaker<br/>per provider}
    B --> N[NVIDIA NIM]
    B --> O[OpenAI]
    B --> M[Gemini]
    G -->|jobs| Q[(Redis)]
    B <--> Q
    W[Worker] <--> Q
    W --> R
    P[Prometheus] -->|scrapes| G
    P -->|scrapes| W
    P --> D[Grafana]
```

| Part | What it does |
|---|---|
| **Gateway API** | OpenAI-compatible chat, a jobs API, usage per run, health and admin endpoints. |
| **Router** | Tries providers in the class's order, skips open breakers, hedges slow `fast` calls. |
| **Circuit breaker** | One per provider, stored in Redis, so every process agrees. Closed, open, half-open. |
| **Redis** | Health windows, breaker state, job queue, idempotency keys, usage totals. |
| **Worker** | Runs queued jobs through the same router and retries with exponential backoff and jitter. |
| **Prometheus and Grafana** | Collect the metrics and show them on one dashboard. |

And one answer for each problem above:

| Problem | How this project solves it |
|---|---|
| Outage takes callers down | **Failover.** Provider-side errors move to the next provider inside the same request; caller errors return at once. |
| No cost attribution | **Every call is costed.** The tenant comes from the API key; `X-Feature` and `X-Run-Id` name the feature and run. |
| Duplicate side effects | **Idempotency keys.** Required on jobs, optional on chat; a repeat returns the first result. |
| A breaker that never heals | **Half-open probes.** After 30 s, 10% of traffic tests the provider; 3 successes close the breaker, 1 failure reopens it. |
| Untested failover | **Fault injection.** `/admin/chaos` breaks or slows any provider on demand, and the benchmarks use it. |

> **Image coming soon:** the request path with the breaker open on one provider.

<!-- ![How it works](docs/screenshots/how-it-works.png) -->

Both request paths, breaker states, design decisions and what did not work: [ARCHITECTURE.md](docs/ARCHITECTURE.md).

---

## Before and after

First-choice provider (NVIDIA NIM) broken for 3 minutes of a 10-minute run, 0.4 requests per second.

| | Single provider | Self-healing gateway |
|---|---|---|
| Availability during a 100%-error outage | 0.0% | **100.0%** |
| Availability during a 12 s latency outage | 0.0% | **100.0%** |
| Availability over the whole run, error / latency outage | 69.6% / 70.0% | **100.0% / 100.0%** |
| p95 latency over the whole run, error outage | 0.3 s (failures return at once) | 1.0 s |
| p95 latency over the whole run, latency outage | 10.0 s | **2.4 s** |
| Research Assistant run, first provider broken mid-run † | not run | **completed**, 28 of 29 calls failed over |
| Graph RAG ingest, every provider broken for 90 s † | not run | **completed after recovery**, 0 duplicate nodes |

† Measured earlier, when Groq was the first-choice provider.

How each number was measured, and what was not measured: [RESULTS.md](docs/RESULTS.md).

---

## Results and screenshots

> **Charts and screenshots coming soon.** The numbers above come from measured runs; the images are not made yet.

| Dashboard during an outage | Breaker recovery | Stack check |
|:---:|:---:|:---:|
| _breaker turns open, traffic reroutes_ | _half-open probes, then closed_ | _`check_stack.sh`: every service PASS_ |

<!-- | ![Dashboard during an outage](docs/screenshots/dashboard-outage.png) | ![Breaker recovery](docs/screenshots/dashboard-recovery.png) | ![Stack check](docs/screenshots/check-stack.png) | -->

| Availability by mode | Latency by mode | Cost by feature |
|:---:|:---:|:---:|
| _single provider against the gateway_ | _p95 during each outage type_ | _spend per tenant and feature_ |

<!-- | ![Availability by mode](docs/screenshots/chart-availability.png) | ![Latency by mode](docs/screenshots/chart-latency.png) | ![Cost by feature](docs/screenshots/cost-by-feature.png) | -->

---

## Part of a connected system

This is one of four projects. Each has its own repo and is useful on its own.

| Project | What it does | How it uses the gateway |
|---|---|---|
| [Graph RAG](https://github.com/HarshaVardhanRobba/Graph-Rag) | Answers questions about arXiv papers with a knowledge graph plus vector search | chat calls go through it: extraction as `bulk` jobs, routing and planning as `fast`, answers as `smart` |
| [Multi-Agent Research Assistant](https://github.com/HarshaVardhanRobba/Multi-agent-research-assistance) | Researches a question on the live web and returns a cited report | every model call: planner and writer `smart`, researcher and supervisor `fast`; run cost read from `/v1/usage` |
| [LLM-as-judge](https://github.com/HarshaVardhanRobba/LLM-as-judge) | Scores Graph RAG answers against a rubric (in progress) | not connected: it calls its judge model directly through LiteLLM |

Feature headers per call and how the projects fit together: [ECOSYSTEM.md](docs/ECOSYSTEM.md).

---

## Setup info

### Prerequisites

| | Windows | Linux | macOS |
|---|---|---|---|
| **Docker** with Compose v2 | [Docker Desktop](https://www.docker.com/products/docker-desktop/) | [Docker Engine](https://docs.docker.com/engine/install/) + Compose plugin | [Docker Desktop](https://www.docker.com/products/docker-desktop/) |
| **Git** | [Git for Windows](https://git-scm.com/download/win) (includes Git Bash) | your package manager | `brew install git` |
| **Python 3.13** (tests and scripts only) | [python.org](https://www.python.org/downloads/) | your package manager | `brew install python@3.13` |
| **make** (optional) | `winget install ezwinports.make` | usually installed | Xcode command line tools |

You also need API keys for [NVIDIA NIM](https://build.nvidia.com), OpenAI and Gemini.

### 1. Clone

```bash
git clone https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway.git
cd Self-healing-LLM-gateway
```

### 2. Set the environment

```bash
cp .env.example .env                 # Linux and macOS
```

```powershell
Copy-Item .env.example .env          # Windows (PowerShell)
```

Then fill in these values in `.env`:

| Variable | Value |
|---|---|
| `NVIDIA_NIM_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY` | your provider keys |
| `GATEWAY_KEYS` | one key per tenant that you make up: `research-assistant:<key>,graph-rag:<key>,loadtest:<key>` |
| `ADMIN_KEY` | any long random string; needed for `/admin` and the chaos scripts |

Model names already have values in `.env.example`.

### 3. Start it

Same on every OS:

```bash
docker network create llm-net        # first time only; client projects reach the gateway through it
docker compose up -d --build         # Redis, gateway on :8000, worker, Prometheus on :9090, Grafana on :3000
bash scripts/check_stack.sh          # PASS/FAIL for every service (on Windows, bash comes with Git)
```

With `make` installed, `make up` and `make check` do the same.

### 4. Send a first request

Use one of the keys from `GATEWAY_KEYS`.

Linux and macOS:

```bash
curl http://localhost:8000/v1/chat/completions \
  -H "Authorization: Bearer <tenant-key>" \
  -H "X-Feature: smoke-test" -H "X-Request-Id: first-request-1" \
  -H "Content-Type: application/json" \
  -d '{"model": "fast", "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 200}'
```

Windows (PowerShell's `curl` is a different command, so use `Invoke-RestMethod`):

```powershell
$headers = @{
  "Authorization" = "Bearer <tenant-key>"
  "X-Feature"     = "smoke-test"
  "X-Request-Id"  = [guid]::NewGuid().ToString()
}
Invoke-RestMethod -Method Post -Uri http://localhost:8000/v1/chat/completions -Headers $headers `
  -ContentType "application/json" `
  -Body '{"model": "fast", "messages": [{"role": "user", "content": "Say hi"}], "max_tokens": 200}'
```

Keep `max_tokens` at a few hundred: some models spend a tiny budget on reasoning and answer with nothing.

Then open the dashboard at **http://localhost:3000/d/llm-gateway** (admin/admin unless you changed it).

<details>
<summary>More API examples: queue a job, read usage, break a provider</summary>

Linux, macOS and Git Bash:

```bash
export KEY="<tenant-key>" ADMIN="<the ADMIN_KEY from .env>"

# Queue a deferrable job (Idempotency-Key is required)
curl -X POST http://localhost:8000/v1/jobs \
  -H "Authorization: Bearer $KEY" -H "X-Feature: demo" -H "X-Request-Id: r1" -H "X-Run-Id: run-1" \
  -H "Idempotency-Key: demo-1" -H "Content-Type: application/json" \
  -d '{"model": "bulk", "messages": [{"role": "user", "content": "Say ok"}]}'

# Read the job (use the job_id returned above). Once its status is "done", the run's usage exists.
curl http://localhost:8000/v1/jobs/<job_id> -H "Authorization: Bearer $KEY" -H "X-Feature: demo" -H "X-Request-Id: r2"
curl http://localhost:8000/v1/usage/run-1   -H "Authorization: Bearer $KEY" -H "X-Feature: demo" -H "X-Request-Id: r3"

# Breaker states, then 100% errors on one provider for 3 minutes
curl http://localhost:8000/admin/breakers -H "X-Admin-Key: $ADMIN"
bash scripts/chaos.sh break nvidia_nim 180
```

Windows (PowerShell):

```powershell
$h = @{ Authorization = "Bearer <tenant-key>"; "X-Feature" = "demo"; "X-Request-Id" = "r1"
        "X-Run-Id" = "run-1"; "Idempotency-Key" = "demo-1" }
$job = Invoke-RestMethod -Method Post -Uri http://localhost:8000/v1/jobs -Headers $h -ContentType "application/json" `
  -Body '{"model": "bulk", "messages": [{"role": "user", "content": "Say ok"}]}'
Start-Sleep -Seconds 5               # usage appears once the job's status is "done"
Invoke-RestMethod -Uri "http://localhost:8000/v1/jobs/$($job.job_id)" -Headers $h
Invoke-RestMethod -Uri http://localhost:8000/v1/usage/run-1 -Headers $h
Invoke-RestMethod -Uri http://localhost:8000/admin/breakers -Headers @{ "X-Admin-Key" = "<ADMIN_KEY>" }
```

Every endpoint is listed in [API.md](docs/API.md).

</details>

### 5. Run the tests (optional)

The tests run offline and need no keys or running services.

```bash
# Linux and macOS
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest -q
```

```powershell
# Windows (PowerShell)
python -m venv .venv                  # needs Python 3.13 (check: python --version)
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pytest -q
```

Every setting, the Docker services and deployment notes: [SETUP.md](docs/SETUP.md).

---

## Project structure

```text
.
├── gateway/
│   ├── main.py             # web API: chat, jobs, usage, health, metrics, admin
│   ├── router.py           # provider order per class, failover, hedged requests
│   ├── breaker.py          # circuit breaker per provider, state in Redis
│   ├── health.py           # 60-second window of errors and latency per provider
│   ├── providers.py        # one provider call through LiteLLM, error type and cost
│   ├── outcomes.py         # which errors count against a provider
│   ├── config.py           # request classes, models, thresholds, tenants
│   ├── jobs.py             # job storage, queue and retry delay
│   ├── worker.py           # background worker that runs queued jobs
│   ├── idempotency.py      # replay and conflict rules for repeated chat calls
│   ├── usage.py            # cost and call totals per run
│   ├── chaos.py            # fault injection
│   ├── metrics.py          # Prometheus metrics
│   ├── hooks.py            # what happens after every call: log, metrics, health, breaker
│   ├── schemas.py          # request body and caller context
│   └── redis_client.py     # the shared Redis connection
├── scripts/                # stack check, smoke test, chaos CLI, load generator, benchmarks
├── tests/                  # offline tests on fakeredis and fake providers
├── ops/                    # Prometheus config, Grafana datasource and dashboard
├── docs/                   # results, architecture, setup, API, testing, connected projects
├── docker-compose.yml      # the five services
├── Dockerfile              # image for the gateway and the worker
├── Makefile                # shortcuts for the commands above
├── requirements.txt        # Python dependencies
└── .env.example            # every setting, with empty secrets
```

---

## Learn more

| Document | What is in it |
|---|---|
| [Results](docs/RESULTS.md) | every benchmark table, how it was measured, the end-to-end runs, what is not measured |
| [Architecture](docs/ARCHITECTURE.md) | both request paths, breaker states, hedging, design decisions, production safety, what did not work, open issues |
| [Setup and deployment](docs/SETUP.md) | install per OS, Docker services, every configuration variable |
| [API and code map](docs/API.md) | endpoints, headers, error shapes, what each file does |
| [Testing](docs/TESTING.md) | the offline suite, live checks, chaos and benchmark scripts |
| [Connected projects](docs/ECOSYSTEM.md) | the four projects and how they connect |

## Tech stack

| Layer | Technology |
|---|---|
| API | FastAPI (Python 3.13) |
| Provider calls and pricing | LiteLLM |
| Providers | NVIDIA NIM, OpenAI, Gemini |
| Shared state and queue | Redis |
| Metrics and dashboard | Prometheus, Grafana |
| Packaging | Docker Compose |
| Tests | pytest, fakeredis |

## Inspiration

This started because I wanted to do research of my own and kept running into hurdles along the way. Rather than work
around them, I decided to build what I needed. I searched the internet, read research papers and watched videos on
YouTube until I found an approach that worked, and this project is the result.

## Contributing and license

Contributions are welcome: see [CONTRIBUTING.md](CONTRIBUTING.md). Released under the [MIT License](LICENSE).

<div align="center">
<sub>Built with FastAPI, LiteLLM, Redis, Prometheus and Grafana.</sub>
</div>
