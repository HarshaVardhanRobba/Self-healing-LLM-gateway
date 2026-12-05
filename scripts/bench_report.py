"""Turn benchmark runs (from scripts/chaos_demo.sh) into numbers and the README table.

Usage:
    python scripts/bench_report.py bench/<run>                  # one run: print and write summary.json
    python scripts/bench_report.py bench/*/ --update-readme     # all runs: fill README "## Results"

Per run, from requests.jsonl (client view), phases.json and gateway.log (`docker compose logs -t`):
    availability    share of requests answered 200, overall and during the outage window
    p95             client-side latency, overall and during the outage
    time to detect  first failure of the broken provider -> its breaker opens
                    (latency variant: chaos start -> breaker opens)
    time to recover chaos cleared -> breaker closed again
    hedging         hedges fired / requests, and extra spend: each hedge is assumed to cost
                    one average call (an upper bound: the cancelled loser may be billed less)

Chaos start/clear times come from the gateway's own "[chaos]" log lines, so detect/recover
are measured on one clock.
"""

import argparse
import json
import math
import re
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
NAMES = {"nvidia_nim": "NVIDIA NIM", "openai": "OpenAI", "gemini": "Gemini"}
LINE = re.compile(r"^(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d+))?Z\s+(.*)$")


def ts(date: str, frac: str | None) -> float:
    return datetime.fromisoformat(f"{date}.{(frac or '0')[:6]:0<6}+00:00").timestamp()


def percentile(values: list[float], p: float) -> float | None:
    values = sorted(values)
    if not values:
        return None
    return values[max(1, math.ceil(p / 100 * len(values))) - 1]


def read_log(path: Path) -> list[tuple[float, str]]:
    events = []
    if not path.exists():
        return events
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        m = LINE.match(raw.strip())
        if m:
            events.append((ts(m.group(1), m.group(2)), m.group(3)))
    return events


def first(events, after: float, pattern: str) -> float | None:
    rx = re.compile(pattern)
    return next((t for t, msg in events if t >= after and rx.search(msg)), None)


def window(requests: list[dict], lo: float, hi: float) -> dict:
    sel = [r for r in requests if lo <= r["t"] < hi]
    ok = [r for r in sel if r["status"] == 200]
    return {
        "requests": len(sel),
        "availability": len(ok) / len(sel) if sel else None,
        "p95_s": percentile([r["latency_s"] for r in sel], 95),
    }


def analyse(run: Path) -> dict:
    phases = json.loads((run / "phases.json").read_text())
    requests = [json.loads(line) for line in (run / "requests.jsonl").read_text().splitlines() if line.strip()]
    events = read_log(run / "gateway.log")
    providers = phases["provider"].split(",")  # one or more broken providers
    alt = "|".join(re.escape(p) for p in providers)

    # Chaos times from the gateway's clock when available, else the script's.
    outage_start = first(events, phases["start"] - 60, rf"\[chaos\] (?:{alt}): error_rate=") or phases["outage_start"]
    outage_end = first(events, outage_start + 1, rf"\[chaos\] (?:{alt}): cleared") or phases["outage_end"]

    s = {
        "run": run.name,
        "variant": phases["variant"],
        "mode": phases["mode"],
        "provider": phases["provider"],
        "request_class": phases["request_class"],
        "rps": phases.get("rps"),
        "overall": window(requests, phases["start"], phases["end"] + 1),
        "outage": window(requests, phases["outage_start"], phases["outage_end"]),
        "after": window(requests, phases["outage_end"], phases["end"] + 1),
        "served_by": {},
    }
    for r in requests:
        key = r.get("provider") or f"failed {r['status']}"
        s["served_by"][key] = s["served_by"].get(key, 0) + 1

    # Per broken provider: detect = first failure (or chaos start) -> OPEN; recover = cleared -> CLOSED.
    detects, recovers, all_recovered = [], [], True
    for p in providers:
        opened = first(events, outage_start, rf"\[breaker\] {re.escape(p)} \w+ -> OPEN")
        if opened is None:
            continue
        first_fail = first(events, outage_start, rf"failover: {re.escape(p)} |hedge: {re.escape(p)} ")
        detect_from = first_fail if (phases["variant"] == "errors" and first_fail) else outage_start
        detects.append(opened - detect_from)
        closed = first(events, outage_end, rf"\[breaker\] {re.escape(p)} HALF_OPEN -> CLOSED")
        if closed is None:
            all_recovered = False
        else:
            recovers.append(closed - outage_end)
    s["time_to_detect_s"] = round(min(detects), 1) if detects else None
    s["time_to_recover_s"] = round(max(recovers), 1) if recovers and all_recovered else None
    s["breaker_transitions"] = [
        f"+{t - phases['start']:.0f}s {msg.split('[breaker] ', 1)[1]}"
        for t, msg in events
        if "[breaker] " in msg and msg.split("[breaker] ", 1)[1].split(" ", 1)[0] in providers
    ]

    hedges = sum(1 for _, msg in events if "hedge fired" in msg)
    ok = [r for r in requests if r["status"] == 200]
    total_cost = sum(r.get("cost_usd", 0) for r in ok)
    avg_cost = total_cost / len(ok) if ok else 0
    s["hedges"] = hedges
    s["hedge_rate"] = hedges / len(requests) if requests else None
    # Is the hedged provider billed? If its successful calls all cost $0 (a free tier, or a model LiteLLM
    # has no price for), the cancelled call's cost can't be measured.
    primary_billed = any(r.get("cost_usd", 0) > 0 for r in ok if r.get("provider") == providers[0])
    s["primary_name"] = NAMES.get(providers[0], providers[0])
    s["spend_measurable"] = hedges == 0 or primary_billed
    if hedges == 0:
        s["hedge_extra_spend"] = 0.0
    elif primary_billed and total_cost:
        s["hedge_extra_spend"] = hedges * avg_cost / total_cost
    else:
        s["hedge_extra_spend"] = None
    s["cost_usd"] = round(total_cost, 6)
    return s


def hedge_cell(s: dict) -> str:
    """Hedge overhead column: share of requests hedged and the extra spend (upper bound)."""
    if s["mode"] != "gateway" or s["request_class"] != "fast":
        return "n/a"
    if s["hedges"] == 0:
        return "none hedged, no extra spend"
    if not s["spend_measurable"]:
        return f"{pct(s['hedge_rate'])} hedged; spend not measurable (free provider)"
    return f"{pct(s['hedge_rate'])} hedged, up to +{pct(s['hedge_extra_spend'])} spend"


def pct(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1%}"


def secs(x: float | None) -> str:
    return "n/a" if x is None else f"{x:.1f} s"


def print_run(s: dict) -> None:
    print(f"\n== {s['run']}  ({s['variant']} outage on {s['provider']}, {s['mode']}, class {s['request_class']}, {s['rps']} req/s)")
    print(f"   availability  overall {pct(s['overall']['availability'])}   during outage {pct(s['outage']['availability'])}"
          f"   after {pct(s['after']['availability'])}")
    print(f"   p95           overall {secs(s['overall']['p95_s'])}   during outage {secs(s['outage']['p95_s'])}")
    print(f"   detect        {secs(s['time_to_detect_s'])}   recover {secs(s['time_to_recover_s'])}")
    print(f"   hedges        {s['hedges']} ({pct(s['hedge_rate'])} of requests), extra spend "
          f"{pct(s['hedge_extra_spend']) if s['spend_measurable'] else 'not measurable'}"
          f"   total cost ${s['cost_usd']:.4f}")
    for line in s["breaker_transitions"]:
        print(f"   breaker {line}")


def latest(summaries: list[dict], variant: str, mode: str, provider: str) -> dict | None:
    runs = [s for s in summaries if s["variant"] == variant and s["mode"] == mode and s["provider"] == provider]
    return max(runs, key=lambda s: s["run"]) if runs else None


def readme_section(summaries: list[dict]) -> str:
    lines = ["## Results", ""]
    rates = sorted({s["rps"] for s in summaries if s.get("rps") is not None})
    if rates and max(rates) < 5:
        lines += [
            "Measured with `scripts/chaos_demo.sh` and `scripts/bench_report.py` at "
            f"{', '.join(f'{r:g}' for r in rates)} req/s. The provider accounts are on free tiers (NVIDIA's free endpoint",
            "is reported at about 40 requests per minute), so a much higher rate measures rate limits, not the outage;",
            "detection and recovery scale with traffic, as noted under each table.",
            "",
        ]
    elif rates:
        lines += [f"Measured with `scripts/chaos_demo.sh` and `scripts/bench_report.py` "
                  f"at {', '.join(f'{r:g}' for r in rates)} req/s.", ""]
    # Single-provider outages first (the main comparison), then multi-provider ones.
    broken_sets = sorted({s["provider"] for s in summaries}, key=lambda p: ("," in p, p))
    groups = [(p, v, t) for p in broken_sets for v, t in (("errors", "100% errors"), ("latency", "12 s added latency"))]
    for provider, variant, title in groups:
        base = latest(summaries, variant, "baseline", provider)
        gw = latest(summaries, variant, "gateway", provider)
        if not (base or gw):
            continue
        ref = gw or base
        lines += [
            f"10-minute load test at {ref['rps']:g} req/s (`{ref['request_class']}` class), with "
            f"{' and '.join(NAMES.get(x, x.capitalize()) for x in provider.split(','))} "
            f"forced to {title} from minute 2 to minute 5.",
            "",
            "| Mode | Availability during outage | Overall availability | p95 latency | Time to detect | Time to recover "
            "| Hedge overhead |",
            "|---|---|---|---|---|---|---|",
        ]
        for label, s, bold in (("Single provider (`FAILOVER_ENABLED=false`)", base, False),
                               ("Self-healing gateway", gw, True)):
            if not s and "," in provider:
                continue  # multi-provider outages were run in gateway mode only
            if not s:
                lines.append(f"| {label} | _not run_ | | | | | |")
                continue
            b = (lambda v: f"**{v}**") if bold else (lambda v: v)
            lines.append(
                f"| {b(label)} | {b(pct(s['outage']['availability']))} | {b(pct(s['overall']['availability']))} "
                f"| {secs(s['overall']['p95_s'])} | {secs(s['time_to_detect_s']) if s['mode'] == 'gateway' else 'n/a'} "
                f"| {secs(s['time_to_recover_s']) if s['mode'] == 'gateway' else 'n/a'} | {hedge_cell(s)} |"
            )
        notes = []
        if base and gw:
            compare = (f"p95 during the outage is {secs(gw['outage']['p95_s'])} with the gateway vs "
                       f"{secs(base['outage']['p95_s'])} without it (overall {secs(gw['overall']['p95_s'])} vs "
                       f"{secs(base['overall']['p95_s'])}).")
            if variant == "errors":
                why = ("Until the breaker opens, a request first tries the broken provider and then the next one, so "
                       "p95 rises. Without failover those requests are fast only because they fail at once.")
            else:
                why = ("Without failover every request waits for the class timeout and then fails. With the gateway "
                       "the hedge answers from another provider after 1.5 s, so p95 is the hedge delay plus one call.")
            notes.append(f"**p95 trade-off:** {compare} {why}")
        if gw:
            if gw["time_to_detect_s"] is not None:
                notes.append(
                    f"**Detection** needs at least 10 calls to the provider in the 60 s window, so at "
                    f"{gw['rps']:g} req/s it takes about {10 / gw['rps']:.0f} s of traffic; at 5 req/s that is about 2 s."
                )
            else:
                notes.append(
                    "**Detection:** the breaker did not open. On the `fast` class the hedge answers after 1.5 s and "
                    "the slow call is cancelled, and cancelled calls are not counted against the provider, so its "
                    "latency never reaches the breaker. Availability holds because every request is hedged."
                    if variant == "latency" and gw["request_class"] == "fast" else
                    "**Detection:** the broken providers were only backups and received almost no traffic, so their "
                    "breakers had nothing to judge. Callers were unaffected."
                    if "," in provider else
                    "**Detection:** the breaker did not open during the outage."
                )
            if gw["time_to_recover_s"] is not None:
                probe_s = 3 / (gw["rps"] * 0.1)
                notes.append(
                    f"**Recovery** needs the 30 s cooldown to end and then 3 successful probes, and probes are only "
                    f"10% of traffic: at {gw['rps']:g} req/s that is one probe every {1 / (gw['rps'] * 0.1):.0f} s, "
                    f"so about {probe_s:.0f} s of probing after the cooldown (and more when a cooldown is still "
                    f"running at the moment the outage clears). At 5 req/s the same takes about "
                    f"{30 + 3 / 0.5:.0f} s."
                )
        if gw and gw["request_class"] == "fast":
            n_req = gw["overall"]["requests"]
            if gw["hedges"] == 0:
                notes.append(
                    "**Hedge overhead:** no request was hedged (every call finished before the 1.5 s hedge delay), "
                    "so hedging added no cost."
                )
            elif not gw["spend_measurable"]:
                notes.append(
                    f"**Hedge overhead:** {gw['hedges']} of {n_req} requests ({pct(gw['hedge_rate'])}) fired a hedge. "
                    f"A hedge calls a second provider and cancels the slower call, so a hedged request is billed "
                    f"twice when both providers charge. Here the cancelled call went to {gw['primary_name']}, a free "
                    f"provider that LiteLLM has no price for (recorded as $0), so the extra spend cannot be measured. "
                    f"On a paid provider it would be up to {pct(gw['hedge_rate'])} of `fast` spend. The visible cost "
                    f"is latency: each hedged request waits the 1.5 s hedge delay."
                )
            else:
                notes.append(
                    f"**Hedge overhead:** hedging roughly doubles spend on each hedged call, because two providers are "
                    f"called and the loser is cancelled after it may already have been billed. {gw['hedges']} of "
                    f"{n_req} requests ({pct(gw['hedge_rate'])}) were hedged, so total `fast` spend "
                    f"rises by up to {pct(gw['hedge_extra_spend'])}. That is an upper bound: the cancelled call is "
                    f"assumed billed in full, because its real cost is never reported back. The trade-off is "
                    f"latency: without the hedge those requests would wait for the slow provider."
                )
        if notes:
            lines += [""] + [f"- {n}" for n in notes]
        lines.append("")
    lines.append("Reproduce: `bash scripts/chaos_demo.sh [--variant latency] [--failover false] [--rps 0.4]`, "
                 "then `python scripts/bench_report.py bench/*/ --update-readme --rps <rate>`.")
    lines.append("")
    return "\n".join(lines)


def update_readme(summaries: list[dict]) -> None:
    path = ROOT / "README.md"
    raw = path.read_text(encoding="utf-8")
    nl = "\r\n" if "\r\n" in raw else "\n"
    text = raw.replace("\r\n", "\n")
    start = text.index("## Results")
    # Replace only the benchmark tables: stop at the end-to-end section, the screenshot
    # marker or the next top-level section, whichever comes first.
    ends = [i for i in (text.find(m, start) for m in ("### End-to-end", "<!-- Screenshot", "\n## ")) if i > start]
    end = min(ends)
    text = text[:start] + readme_section(summaries) + "\n" + text[end:]
    path.write_text(text.replace("\n", nl), encoding="utf-8", newline="")
    print(f"\nREADME.md Results section updated from {len(summaries)} run(s).")


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("runs", nargs="+", type=Path)
    ap.add_argument("--update-readme", action="store_true")
    ap.add_argument("--rps", type=float, help="only use runs at this request rate")
    args = ap.parse_args()

    summaries = []
    for run in args.runs:
        if not (run / "phases.json").exists():
            continue
        s = analyse(run)
        if args.rps is not None and s["rps"] != args.rps:
            continue
        (run / "summary.json").write_text(json.dumps(s, indent=2))
        print_run(s)
        summaries.append(s)
    if args.update_readme and summaries:
        update_readme(summaries)


if __name__ == "__main__":
    main()
