# Setup and deployment

[← Back to README](../README.md)

## Prerequisites

| | Windows | Linux | macOS |
|---|---|---|---|
| Docker with Compose v2 | Docker Desktop | Docker Engine + Compose plugin | Docker Desktop |
| Git | Git for Windows (includes Git Bash) | package manager | `brew install git` |
| Python 3.13 (tests and scripts only) | python.org | package manager | `brew install python@3.13` |
| make (optional) | `winget install ezwinports.make` or `choco install make` | usually installed | Xcode command line tools |

API keys for NVIDIA NIM (build.nvidia.com), OpenAI and Gemini.

## Linux and macOS

```bash
git clone https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway.git
cd Self-healing-LLM-gateway
cp .env.example .env          # then fill in provider keys, GATEWAY_KEYS and ADMIN_KEY
make up                       # creates the llm-net network once, builds and starts all five services
make check                    # PASS/FAIL for every service
```

Python environment for tests and scripts:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
make test
```

`make help` lists the other targets (`logs`, `ps`, `smoke`, `bench`, `reset`, ...).

## Windows (PowerShell)

```powershell
git clone https://github.com/HarshaVardhanRobba/Self-healing-LLM-gateway.git
cd Self-healing-LLM-gateway
Copy-Item .env.example .env   # then edit .env: provider keys, GATEWAY_KEYS and ADMIN_KEY
docker network create llm-net # once per machine
docker compose up -d --build  # builds and starts all five services
bash scripts/check_stack.sh   # PASS/FAIL for every service
```

Python environment for tests and scripts:

```powershell
python -m venv .venv                  # needs Python 3.13 (check: python --version)
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m pytest -q
```

The `.sh` scripts and the Makefile need a POSIX shell: run them from Git Bash.

## Services

| Service | Image | Host port | State |
|---|---|---|---|
| `gateway` | built from `Dockerfile` (non-root) | 8000 | stateless; also joins the external `llm-net` network |
| `worker` | same image, `python -m gateway.worker` | none (metrics on 9101 inside the network) | stateless |
| `redis` | `redis:7-alpine`, AOF persistence | 6380 | volume `redis-data`: breakers, health windows, jobs, idempotency keys, usage |
| `prometheus` | `prom/prometheus` | 9090 | volume `prometheus-data` |
| `grafana` | `grafana/grafana`, provisioned datasource and dashboard | 3000 | volume `grafana-data` |

| URL | What |
|---|---|
| http://localhost:8000/docs | API docs |
| http://localhost:3000/d/llm-gateway | dashboard (`GRAFANA_ADMIN_USER` / `GRAFANA_ADMIN_PASSWORD`, admin/admin by default) |
| http://localhost:9090 | Prometheus |

## Deployment

The stack runs on one machine with Docker Compose. There is no cloud deployment.

- **Start or update:** `make up`, or `docker network create llm-net` (once) and `docker compose up -d --build`.
  Every service has `restart: unless-stopped`. Gateway and worker wait for a healthy Redis; Grafana waits for
  Prometheus.
- **Check:** `make check` or `bash scripts/check_stack.sh`: gateway, metrics, Redis, both Prometheus targets, Grafana
  and the dashboard.
- **After editing `.env`:** `.env` is read when a container is created, so run
  `docker compose up -d --force-recreate gateway worker`. A plain restart keeps the old values.
- **After editing code:** add `--build`; the code is copied into the image.
- **One uvicorn process.** Prometheus counters live in process memory; more than one process would need
  `prometheus_client` multiprocess mode.
- **Baseline mode** (benchmarks only): `FAILOVER_ENABLED=false docker compose up -d gateway worker`.
- **Stop:** `make down` (`docker compose down`) keeps the data. `make reset` (`docker compose down -v`) deletes every
  volume; `make reset` asks first.
- **Local use only, as configured.** Ports bind to all interfaces and Grafana defaults to admin/admin. On a shared
  network, set `GRAFANA_ADMIN_PASSWORD`, bind ports to `127.0.0.1` in `docker-compose.yml`, and keep `ADMIN_KEY`
  secret.

## Connecting a client project

Only the `gateway` service joins the external `llm-net` network; Redis, worker, Prometheus and Grafana stay private.
The client's API container joins `llm-net` too.

| Where the client runs | Base URL |
|---|---|
| In Docker on `llm-net` | `http://gateway:8000/v1` |
| On the host | `http://localhost:8000/v1` |

Both client projects read the base URL from `GATEWAY_URL` (for example `GATEWAY_URL=http://gateway:8000/v1`) and
their key from `GATEWAY_KEY`. Each sends its own key from the gateway's `GATEWAY_KEYS` as
`Authorization: Bearer <key>`.

## Configuration

Set in `.env` (copy `.env.example`):

| Variable | Purpose | Value in `.env.example` |
|---|---|---|
| `NVIDIA_NIM_API_KEY` | NVIDIA NIM key | empty |
| `OPENAI_API_KEY` | OpenAI key | empty |
| `GEMINI_API_KEY` | Gemini key | empty |
| `NVIDIA_NIM_FAST_MODEL` | model behind `fast` and `bulk` | `nvidia/nemotron-3.5-bolt-e4b` |
| `NVIDIA_NIM_SMART_MODEL` | model behind `smart` | `nvidia/nemotron-3-ultra-550b-a55b` |
| `OPENAI_FAST_MODEL` | model behind `fast` and `bulk` | `gpt-4o-mini` |
| `OPENAI_SMART_MODEL` | model behind `smart` | `gpt-6.2-sol` |
| `GEMINI_FAST_MODEL` | model behind `fast` and `bulk` | `gemini-3.5-flash-lite` |
| `GEMINI_SMART_MODEL` | model behind `smart` | `gemini-3.6-flash` |
| `GATEWAY_KEYS` | tenants, as `tenant:key,tenant:key` | tenant names with empty keys |
| `ADMIN_KEY` | secret for `/admin/*`; those endpoints are disabled when empty | empty |
| `GRAFANA_ADMIN_USER`, `GRAFANA_ADMIN_PASSWORD` | Grafana login | `admin`, `admin` |
| `REDIS_URL` | Redis when running the gateway on the host; Compose sets it inside containers | `redis://localhost:6380/0` |
| `FAILOVER_ENABLED` | `false` = single-provider baseline | `true` |
| `NVIDIA_NIM_API_BASE`, `OPENAI_API_BASE`, `GEMINI_API_BASE` | optional: override a provider's endpoint | not set |

Settings in [`gateway/config.py`](../gateway/config.py):

| Setting | Value |
|---|---|
| Health window / minimum calls | 60 s / 10 |
| Open at error rate / p95 | 50% / 8 s |
| Cooldown / probe share / probes to close | 30 s / 10% / 3 |
| Worker concurrency / poll / batch | 8 / 0.5 s / 20 |
| Job attempts / backoff base / cap | 8 / 2 s / 300 s |
| Provider order, timeouts, hedging | per request class |
