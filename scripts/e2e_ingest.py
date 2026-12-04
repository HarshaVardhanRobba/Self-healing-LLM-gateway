"""End-to-end demo with Project 1 (Graph RAG): break ALL providers during an ingestion.

    python scripts/e2e_ingest.py --query 'all:"tail latency"' --max-papers 2 --max-chunks 8

1. Records the graph's node counts and the gateway's job count for tenant graph-rag.
2. Starts an ingestion (POST /ingest on Graph RAG). Its KG extraction runs as gateway
   jobs (class "bulk", one Idempotency-Key per chunk).
3. Breaks every provider (100% server_error) just before the ingest starts, for --outage
   seconds. Jobs fail, back off and pile up in gw:queue; then chaos is cleared and the
   worker drains the queue. Queue depth is sampled every 2 s.
4. Runs the SAME ingestion again with no chaos: every chunk is cached, so nothing new is
   extracted and the node counts must not change.
5. Checks for duplicates: nodes sharing an id in Neo4j, and jobs per Idempotency-Key in
   the gateway (a resubmitted key must return the same job).

Reads ADMIN_KEY from this repo's .env and API_KEY (X-API-Key, if set) from Graph RAG's
.env. Neo4j is queried inside its container with the container's own credentials.
"""

import argparse
import json
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_GR = Path(r"C:\Users\robba\OneDrive\Desktop\Graph Rag")
NEO4J = "graph-rag-neo4j"
REDIS = "litellm-redis-1"
TENANT = "graph-rag"


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def sh(*cmd: str) -> str:
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout


def cypher(query: str) -> list[list[str]]:
    out = sh("docker", "exec", NEO4J, "sh", "-c",
             f'cypher-shell -u neo4j -p "$(printenv NEO4J_AUTH | cut -d/ -f2)" --format plain "{query}"')
    rows = [line.split(", ") for line in out.strip().splitlines()[1:] if line.strip()]
    return [[c.strip('"') for c in row] for row in rows]


def node_counts() -> dict[str, int]:
    return {label: int(n) for label, n in cypher(
        "MATCH (n) RETURN labels(n)[0] AS label, count(*) AS n ORDER BY label")}


def duplicate_ids() -> list[list[str]]:
    return cypher("MATCH (n) WITH labels(n)[0] AS label, coalesce(n.id, n.chunk_id) AS id, count(*) AS c "
                  "WHERE id IS NOT NULL AND c > 1 RETURN label, id, c LIMIT 20")


def redis(*args: str) -> str:
    return sh("docker", "exec", REDIS, "redis-cli", *args).strip()


def tenant_jobs() -> list[dict]:
    ids = redis("ZRANGE", f"gw:jobs:{TENANT}", "0", "-1").splitlines()
    jobs = []
    for jid in ids:
        raw = redis("GET", f"gw:job:{jid}")
        if raw:
            jobs.append(json.loads(raw))
    return jobs


def run_ingest(gr: httpx.Client, body: dict, on_poll=None, timeout: float = 1800) -> dict:
    resp = gr.post("/ingest", json=body)
    resp.raise_for_status()
    job = resp.json()
    seen = 0
    t0 = time.time()
    while True:
        job = gr.get(f"/ingest/{job['job_id']}").json()
        for line in job.get("log", [])[seen:]:
            log(f"  graph-rag: {line[:150]}")
        seen = len(job.get("log", []))
        if on_poll:
            on_poll(job)
        if job["status"] in ("done", "failed") or time.time() - t0 > timeout:
            return job
        time.sleep(2)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--gr-dir", type=Path, default=DEFAULT_GR)
    ap.add_argument("--gr-url", default="http://localhost:8002")
    ap.add_argument("--gateway", default="http://localhost:8000")
    ap.add_argument("--query", default='all:"tail latency"')
    ap.add_argument("--max-papers", type=int, default=2)
    ap.add_argument("--max-chunks", type=int, default=8)
    ap.add_argument("--outage", type=float, default=90)
    args = ap.parse_args()

    gw_env = dotenv_values(ROOT / ".env")
    gr_env = dotenv_values(args.gr_dir / ".env")
    admin = {"X-Admin-Key": gw_env.get("ADMIN_KEY") or ""}
    gw = httpx.Client(base_url=args.gateway, timeout=30)
    gr_headers = {"X-API-Key": gr_env["API_KEY"]} if gr_env.get("API_KEY") else {}
    gr = httpx.Client(base_url=args.gr_url, timeout=60, headers=gr_headers)
    providers = list(gw.get("/admin/breakers", headers=admin).json())
    for p in providers:
        gw.delete(f"/admin/chaos/{p}", headers=admin)
        gw.post(f"/admin/breakers/{p}/reset", headers=admin)

    before_nodes = node_counts()
    before_jobs = {j["id"] for j in tenant_jobs()}
    log(f"before: nodes {before_nodes}  gateway jobs for {TENANT}: {len(before_jobs)}")
    started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    body = {"query": args.query, "max_papers": args.max_papers, "max_chunks": args.max_chunks}

    # --- Ingestion with an outage --------------------------------------------------------
    depth: list[tuple[float, int]] = []
    state = {"broken_at": None, "cleared_at": None}
    t0 = time.time()

    def on_poll(_job: dict) -> None:
        d = int(redis("ZCARD", "gw:queue") or 0)
        depth.append((time.time() - t0, d))
        now = time.time()
        if not state["cleared_at"] and now - state["broken_at"] >= args.outage:
            for p in providers:
                gw.delete(f"/admin/chaos/{p}", headers=admin)
            state["cleared_at"] = now
            log(">>> chaos cleared on all providers; the worker should drain the queue")
        if len(depth) % 5 == 0:
            log(f"  queue depth {d}")

    # Break everything BEFORE the ingest starts: chaos applies when a call starts, so jobs
    # the worker had already picked up would otherwise finish normally.
    for p in providers:
        gw.post(f"/admin/chaos/{p}", headers=admin, json={"error_rate": 1.0, "error_type": "server_error"})
    state["broken_at"] = time.time()
    log(f">>> ALL providers broken ({', '.join(providers)}) for {args.outage:.0f}s")
    log(f"ingest #1 (with outage): {body}")
    first = run_ingest(gr, body, on_poll)
    if state["broken_at"] and not state["cleared_at"]:
        for p in providers:
            gw.delete(f"/admin/chaos/{p}", headers=admin)
    log(f"ingest #1 finished: status={first['status']} error={first.get('error')}")
    after_first = node_counts()

    # --- Same ingestion again, no chaos ------------------------------------------------
    log("ingest #2 (same request, no chaos)")
    second = run_ingest(gr, body)
    log(f"ingest #2 finished: status={second['status']} error={second.get('error')}")
    after_second = node_counts()

    # --- Evidence -----------------------------------------------------------------------
    new_jobs = [j for j in tenant_jobs() if j["id"] not in before_jobs]
    keys = [j.get("idempotency_key") for j in new_jobs]
    logs = sh("docker", "compose", "--project-directory", str(ROOT), "logs", "--no-log-prefix",
              "--since", started_iso, "gateway")
    dup_submits = sum(1 for line in logs.splitlines() if f"tenant={TENANT}" in line and "duplicate=True" in line)
    peak = max((d for _, d in depth), default=0)
    drained = next((t for t, d in depth if state["cleared_at"] and t > state["cleared_at"] - t0 and d == 0), None)

    print("\n== Queue depth during ingest #1 (sampled every 2 s)")
    print(f"peak {peak}; outage {state['broken_at'] and round(state['broken_at'] - t0)}s -> "
          f"{state['cleared_at'] and round(state['cleared_at'] - t0)}s; drained to 0 at "
          f"{drained and round(drained)}s")
    print("  " + " ".join(f"{t:.0f}s:{d}" for t, d in depth[::3]))
    print("\n== Gateway jobs created by these ingests")
    statuses: dict[str, int] = {}
    for j in new_jobs:
        statuses[j["status"]] = statuses.get(j["status"], 0) + 1
    attempts = sorted(j["attempt"] for j in new_jobs)
    print(f"jobs {len(new_jobs)}, unique Idempotency-Keys {len(set(keys))}, statuses {statuses}, "
          f"attempts per job {attempts}")
    print(f"resubmits answered with the existing job (duplicate=True): {dup_submits}")
    print("\n== Node counts")
    labels = sorted(set(before_nodes) | set(after_first) | set(after_second))
    print(f"  {'label':<10} {'before':>7} {'after #1':>9} {'after #2':>9}")
    for label in labels:
        print(f"  {label:<10} {before_nodes.get(label, 0):>7} {after_first.get(label, 0):>9} "
              f"{after_second.get(label, 0):>9}")
    unchanged = after_first == after_second
    dups = duplicate_ids()
    print(f"\nre-run changed node counts: {'no' if unchanged else 'YES'}")
    print(f"nodes sharing an id: {len(dups)} {dups if dups else ''}")
    print(f"jobs per Idempotency-Key: {'all 1' if len(keys) == len(set(keys)) else 'DUPLICATES'}")
    print(f"ingest #1 result: {first.get('result')}")


if __name__ == "__main__":
    main()
