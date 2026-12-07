# Results

Every number on this page was measured on real runs. Anything not measured is listed under
[Not measured](#not-measured).

[← Back to README](../README.md)

## How the benchmark works

`scripts/chaos_demo.sh` runs one 10-minute test (2026-12-06):

1. It starts the gateway in one of two modes: the self-healing gateway, or the baseline
   (`FAILOVER_ENABLED=false`: first-choice provider only, no breaker, no failover).
2. It clears any injected fault and resets every breaker.
3. `scripts/loadgen.py` sends requests at a fixed rate, with tiny prompts and `max_tokens=20`, to the `fast` class.
4. From minute 2 to minute 5 it injects the outage through `/admin/chaos`: 100% `server_error`, or 12 s of added
   latency.
5. It clears the fault and keeps the load running until minute 10.

`scripts/bench_report.py` then computes, from the request log and the gateway log:

| Metric | Meaning |
|---|---|
| Availability | share of requests answered `200`, during the outage and over the whole run |
| p95 latency | measured by the client |
| Time to detect | first failure of the broken provider to its breaker opening |
| Time to recover | fault cleared to the breaker closing |
| Hedge overhead | share of requests that started a backup call, and the extra spend where it can be measured |

<!-- BENCH:START -->
## Outage benchmarks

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
<!-- BENCH:END -->

## End-to-end with the real projects

Both runs were measured on 2026-12-04, **when Groq was the first-choice provider**. The provider slot is now
NVIDIA NIM; these two runs have not been repeated. The scripts that produced them are not on this branch
(see [TESTING.md](TESTING.md#end-to-end-demo-scripts)).

### Research Assistant, first provider broken mid-run

| Metric | Value |
|---|---|
| Run outcome | **completed, in 48 s** |
| Gateway calls | 29 |
| Calls served by OpenAI after failover | 28 |
| Run cost | $0.028 |
| Who served what | the planner ran before the break (Groq); the researcher (24 calls), supervisor (3) and writer (1) were served by OpenAI after Groq's breaker opened, within 9 s |
| Cost attribution | the dashboard showed cost by feature for planner, researcher, supervisor and writer separately |

### Graph RAG ingest, every provider broken

All three providers failed for 90 s from the start of an ingest.

| Metric | Value |
|---|---|
| Extraction jobs queued | 5 (queue depth 5), drained after the providers recovered |
| Ingest outcome | finished, all 5 chunks extracted |
| Same ingest run again | nothing extracted, every node count unchanged (Author 131, Chunk 52, Method 46, Paper 32, ...) |
| Nodes sharing an id | 0 |
| Jobs per Idempotency-Key | 1 (9 jobs, 9 keys) |

## Live checks on the real stack

Runs against the real Redis, worker and providers are listed in
[TESTING.md](TESTING.md#verified-against-the-real-stack).

## Not measured

- the benchmark at 5 requests per second (above every free tier; the detection and recovery figures at that rate in
  the notes above are arithmetic, not measurements)
- extra spend from hedging when the hedged provider is free
- the two end-to-end runs with NVIDIA NIM as first choice
- latency outages on the `smart` and `bulk` classes
- behaviour under concurrent load beyond the benchmark rate
- answer quality across providers

## Charts

> **Coming soon.** Charts built from the measured runs above.

| Chart | Shows | Data source |
|---|---|---|
| Availability by mode | single provider against the gateway, both outage types | `bench/` run folders (local, gitignored) |
| Latency over a run | p95 before, during and after the outage | `bench/` run folders |
| Requests per provider | the shift to the backup and back | `bench/` run folders |

<!--
Add the images under docs/screenshots/ and list them here:
![Availability by mode](screenshots/chart-availability.png)
![Latency over a run](screenshots/chart-latency.png)
![Requests per provider](screenshots/chart-providers.png)
-->

## Screenshots

> **Coming soon.**

| Screenshot | Shows |
|---|---|
| Dashboard during an outage | breaker open, failovers, availability |
| Breaker recovery | half-open probes, then closed |
| `check_stack.sh` | every service PASS |
| Cost by feature | spend per tenant and feature |

<!--
Add the PNGs under docs/screenshots/ and list them here:
![Dashboard during an outage](screenshots/dashboard-outage.png)
![Breaker recovery](screenshots/dashboard-recovery.png)
![Stack check](screenshots/check-stack.png)
![Cost by feature](screenshots/cost-by-feature.png)
-->

## Demo video

> **Coming soon.**
