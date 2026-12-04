"""End-to-end demo with Project 2 (Multi-Agent Research Assistant): break a provider mid-run.

    python scripts/e2e_research.py
    python scripts/e2e_research.py --ra-dir "C:/path/to/Multi agent Research Assistant" --provider groq

1. Resets the gateway's breakers and chaos, then starts a research run (POST /research).
2. Once the first research pass has finished (stage "researched", about halfway),
   breaks PROVIDER with 100% server_error through the gateway's /admin/chaos.
3. Waits for the run to finish, then clears the chaos.
4. Prints the run's outcome, its gateway usage (GET /v1/usage/{run_id}), cost by
   feature from Prometheus (planner, researcher, supervisor, writer), and which
   providers served each agent before and after the break, from the gateway's logs.

Reads the gateway's ADMIN_KEY from this repo's .env, and the Research Assistant's
API_AUTH_TOKEN and GATEWAY_KEY from its .env. Never prints them.
"""

import argparse
import re
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from pathlib import Path

import httpx
from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_RA = Path(r"C:\Users\robba\OneDrive\Desktop\Multi agent Research Assistant")
QUESTION = ("How do circuit breakers and hedged requests improve the reliability of systems "
            "that call several LLM API providers?")
FINAL = {"completed", "completed_partial", "failed", "budget_exceeded"}
CHAT = re.compile(r"chat tenant=(\S+) feature=(\S+) request_id=\S+ class=(\S+) provider=(\S+) "
                  r"failover=(\S+) cost_usd=(\S+) status=(\d+)")


def log(msg: str) -> None:
    print(f"[{datetime.now(timezone.utc):%H:%M:%S}] {msg}", flush=True)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--ra-dir", type=Path, default=DEFAULT_RA)
    ap.add_argument("--ra-url", default="http://localhost:8001")
    ap.add_argument("--gateway", default="http://localhost:8000")
    ap.add_argument("--prometheus", default="http://localhost:9090")
    ap.add_argument("--provider", default="groq")
    ap.add_argument("--question", default=QUESTION)
    ap.add_argument("--max-sub-questions", type=int, default=3, help="keeps the run short and cheap")
    ap.add_argument("--timeout", type=float, default=900)
    args = ap.parse_args()

    gw_env = dotenv_values(ROOT / ".env")
    ra_env = dotenv_values(args.ra_dir / ".env")
    admin = {"X-Admin-Key": gw_env.get("ADMIN_KEY") or ""}
    ra_token = ra_env.get("API_AUTH_TOKEN") or ""
    ra_key = ra_env.get("GATEWAY_KEY") or ""
    if not (admin["X-Admin-Key"] and ra_token and ra_key):
        raise SystemExit("need ADMIN_KEY in the gateway .env, and API_AUTH_TOKEN + GATEWAY_KEY in the RA .env")

    gw = httpx.Client(base_url=args.gateway, timeout=30)
    ra = httpx.Client(base_url=args.ra_url, timeout=30, headers={"Authorization": f"Bearer {ra_token}"})

    # 1. Clean slate on the gateway.
    for p in gw.get("/admin/breakers", headers=admin).json():
        gw.delete(f"/admin/chaos/{p}", headers=admin)
        gw.post(f"/admin/breakers/{p}/reset", headers=admin)
    started_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    t0 = time.time()

    resp = ra.post("/research", json={"question": args.question,
                                      "budget_overrides": {"max_sub_questions": args.max_sub_questions}})
    resp.raise_for_status()
    run_id = resp.json()["run_id"]
    log(f"research run {run_id} started: {args.question!r}")

    # 2. Poll; break the provider about halfway.
    broken_at = None
    last = None
    while True:
        run = ra.get(f"/research/{run_id}").json()
        stage = run.get("stage") or ""
        state = (run["status"], stage)
        if state != last:
            log(f"status={run['status']} stage={stage}")
            last = state
        # Halfway: the first research pass is done (planner and pass-1 research before the break,
        # pass-2 research, supervisor and writer after it).
        halfway = run["status"] == "writing" or stage.startswith(("researched", "research_done"))
        if broken_at is None and halfway and run["status"] not in FINAL:
            gw.post(f"/admin/chaos/{args.provider}", headers=admin,
                    json={"error_rate": 1.0, "error_type": "server_error"}).raise_for_status()
            broken_at = time.time()
            log(f">>> {args.provider} broken (100% server_error) at {broken_at - t0:.0f}s into the run")
        if run["status"] in FINAL:
            break
        if time.time() - t0 > args.timeout:
            log("timed out waiting for the run")
            break
        time.sleep(3)

    gw.delete(f"/admin/chaos/{args.provider}", headers=admin)
    elapsed = time.time() - t0
    log(f"run finished: status={run['status']} after {elapsed:.0f}s; {args.provider} chaos cleared")

    # 3. Results.
    print("\n== Run")
    report = run.get("report") or ""
    print(f"status: {run['status']}   findings: {run['counts']['findings']}   sources: {run['counts']['sources']}"
          f"   error: {run.get('error')}")
    b = run.get("budget", {})
    print(f"RA budget view: gateway_cost_usd={b.get('gateway_cost_usd')} gateway_calls={b.get('gateway_calls')} "
          f"gateway_failovers={b.get('gateway_failovers')}")

    print("\n== Gateway usage for this run (GET /v1/usage)")
    u = gw.get(f"/v1/usage/{run_id}", headers={"Authorization": f"Bearer {ra_key}", "X-Feature": "e2e-check",
                                               "X-Request-Id": f"e2e-{run_id}"})
    print(u.json() if u.status_code == 200 else f"HTTP {u.status_code} {u.text[:200]}")

    time.sleep(12)  # let Prometheus scrape the last calls (every 5 s)
    print("\n== Prometheus: cumulative cost by feature, tenant research-assistant (the dashboard's series)")
    q = 'sum by (feature) (gw_cost_usd_total{tenant="research-assistant"})'
    try:
        res = httpx.get(f"{args.prometheus}/api/v1/query", params={"query": q}, timeout=10).json()
        for r in sorted(res["data"]["result"], key=lambda r: r["metric"].get("feature", "")):
            print(f"  {r['metric'].get('feature', '?'):<12} ${float(r['value'][1]):.6f}")
    except Exception as exc:  # noqa: BLE001
        print(f"  Prometheus query failed: {exc}")

    print("\n== This run per agent (gateway log): calls, cost, who served it before / after the break")
    logs = subprocess.run(["docker", "compose", "logs", "-t", "--no-log-prefix", "--since", started_iso, "gateway"],
                          cwd=ROOT, capture_output=True, text=True, encoding="utf-8", errors="replace").stdout
    table: dict[tuple[str, str], Counter] = defaultdict(Counter)
    cost: Counter = Counter()
    calls: Counter = Counter()
    for line in logs.splitlines():
        m = CHAT.search(line)
        if not m or m.group(1) != "research-assistant":
            continue
        ts = datetime.fromisoformat(line[:19] + "+00:00").timestamp()
        phase = "after" if broken_at and ts >= broken_at - 1 else "before"
        _, feature, cls, provider, failover, cost_usd, status = m.groups()
        cost[feature] += float(cost_usd)
        calls[feature] += 1
        table[(feature, phase)][f"{provider}{' (failover)' if failover == 'yes' else ''}" if status == "200"
                                else f"HTTP {status}"] += 1
    for feature in sorted(calls):
        print(f"  {feature:<11} {calls[feature]:>3} calls  ${cost[feature]:.6f}")
        for phase in ("before", "after"):
            if (feature, phase) in table:
                print(f"  {'':<11}   {phase:<6} {dict(table[(feature, phase)])}")
    for line in logs.splitlines():
        if f"[breaker] {args.provider} " in line or f"[chaos] {args.provider}" in line:
            print("  " + line[11:19] + " " + line.split(" ", 1)[1].strip())
    if report:
        title = report.get("title") if isinstance(report, dict) else str(report).strip().splitlines()[0]
        sections = len(report.get("sections") or []) if isinstance(report, dict) else None
        print(f"\n== Report: {title!r}" + (f", {sections} sections" if sections is not None else ""))


if __name__ == "__main__":
    main()
