# Testing

[← Back to README](../README.md)

## Offline test suite

```bash
.venv/bin/python -m pytest -q          # Linux and macOS (or: make test)
```

```powershell
.venv\Scripts\python -m pytest -q      # Windows
```

192 tests in 14 files, run in under a minute. Redis is fakeredis and providers are faked: no network, keys or running
services are needed.

| File | Tests | Covers |
|---|---|---|
| `test_chaos.py` | 28 | fault injection and the admin API |
| `test_breaker.py` | 19 | every breaker transition, probing, restart survival |
| `test_api_contract.py` | 19 | OpenAI-compatible request and error contract |
| `test_router.py` | 17 | provider order, failover rules, skips and probes |
| `test_jobs_api.py` | 15 | submit, poll, list, duplicate keys, tenant scoping |
| `test_worker.py` | 15 | claiming, retries, dead and failed jobs, concurrency |
| `test_classify.py` | 14 | error classification |
| `test_hedging.py` | 13 | timing, cancellation, no leaked tasks |
| `test_backoff.py` | 12 | retry delay bounds |
| `test_idempotency.py` | 12 | replay, `409`, `422`, release on failure |
| `test_metrics.py` | 11 | every counter and the `/metrics` endpoint |
| `test_health.py` | 9 | error rate and percentiles over the window |
| `test_call_provider.py` | 6 | one provider call, timeout, cost lookup |
| `test_usage.py` | 2 | chat and job calls adding up per run |

## Checks against the running stack

Linux and macOS terminal, or Git Bash on Windows. The Python scripts use the project's `.venv`.

| Command | What it does |
|---|---|
| `make check` or `bash scripts/check_stack.sh` | PASS/FAIL for gateway, metrics, Redis, Prometheus targets, Grafana, dashboard |
| `make smoke` or `python scripts/smoke_test.py` | one request per class, run usage, and the error cases |
| `make loadtest` or `python scripts/loadgen.py --rps 0.4 --seconds 60` | steady load; prints availability and latency |

`make loadtest` uses 5 requests per second for 10 minutes, which free provider tiers will rate-limit.

## Fault injection

| Command | Effect |
|---|---|
| `bash scripts/chaos.sh break nvidia_nim 180` | 100% `server_error` for 3 minutes |
| `bash scripts/chaos.sh slow nvidia_nim 12000` | 12 s added latency |
| `bash scripts/chaos.sh ratelimit openai 0.5` | half of calls get `rate_limit` |
| `bash scripts/chaos.sh status` | what is active |
| `bash scripts/chaos.sh clear all` | remove every fault |

`make chaos-break` and `make chaos-clear` wrap the first and last. They need `ADMIN_KEY` in `.env`.

## Benchmarks

About 11 minutes per run.

```bash
make bench-all RPS=0.4     # 4 runs: errors and latency, baseline and gateway; then updates docs/RESULTS.md
make bench VARIANT=latency FAILOVER=true RPS=0.4      # one run

# the fifth run in the results: both backups broken
bash scripts/chaos_demo.sh --variant errors --failover true --rps 0.4 --provider openai,gemini
make bench-report RPS=0.4  # rebuild the tables in docs/RESULTS.md from bench/
```

Without `RPS=`, these targets use 5 requests per second.

## Verified against the real stack

These runs used the real Redis, worker and providers.

| What | Result |
|---|---|
| Breaker cycle with a wrong key for the first provider † | Opened after 10 `auth` failures; half-open after 30 s; closed after 3 successful probes. All 45 client requests returned `200`, served by OpenAI while Groq was out. |
| Breaker state across a gateway restart † | The breaker stayed open after the gateway container was recreated. |
| Job retries with every provider failing † | A real worker retried 8 times with full-jitter delays (1.7, 0.7, 12.7, 30.7, 35.4, 78.3, 105.8 s), then marked the job `dead`. |
| Idempotency † | A resubmitted job returned the same `job_id` (`200`, `duplicate: true`); a repeated chat call was replayed with an identical body; the same key with a different body returned `422`. |
| Graph RAG ingest, every provider broken † | Queue depth rose to 5 and drained; a re-run changed nothing; 0 duplicate nodes. |
| Research Assistant run, first provider broken mid-run † | Completed in 48 s; 28 of 29 calls failed over to OpenAI. |
| Outage benchmarks | Five 10-minute runs with NVIDIA NIM first; see [RESULTS.md](RESULTS.md). |

† Run when Groq was the first-choice provider.

## End-to-end demo scripts

The two scripts behind the end-to-end results are **not on this branch**:

| Script | Branch it is on |
|---|---|
| `e2e_research.py` | `Multi-Agent-Research-Assistant` |
| `e2e_ingest.py` | `Graph-Rag` |

They were written while Groq was the first-choice provider and have not been re-run since.
