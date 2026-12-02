#!/usr/bin/env bash
# Check every service of the running stack and print PASS/FAIL per check.
# Usage: bash scripts/check_stack.sh   (or: make check). Exits 1 if any check fails.

set -u
cd "$(dirname "$0")/.."

GATEWAY=${GATEWAY:-http://localhost:8000}
PROMETHEUS=${PROMETHEUS:-http://localhost:9090}
GRAFANA=${GRAFANA:-http://localhost:3000}

# Grafana admin credentials from .env (same defaults as docker-compose.yml).
env_value() { grep "^$1=" .env 2>/dev/null | cut -d= -f2- | tr -d '\r'; }
GF_USER=$(env_value GRAFANA_ADMIN_USER); GF_USER=${GF_USER:-admin}
GF_PASS=$(env_value GRAFANA_ADMIN_PASSWORD); GF_PASS=${GF_PASS:-admin}

# A Python that actually runs (on Windows `python3` can be a Store stub).
PY=""
for candidate in .venv/Scripts/python .venv/bin/python python3 python; do
  if "$candidate" -c "" >/dev/null 2>&1; then PY=$candidate; break; fi
done

failures=0
check() {  # check "name" command...
  local name=$1; shift
  local detail
  if detail=$("$@" 2>&1); then
    printf 'PASS  %-34s %s\n' "$name" "$detail"
  else
    printf 'FAIL  %-34s %s\n' "$name" "$detail"
    failures=$((failures + 1))
  fi
}

json() {  # json '<python expression on d>' < body
  "$PY" -c "import json,sys; d=json.load(sys.stdin); r=$1; print(r[1]); sys.exit(0 if r[0] else 1)"
}

gateway_healthz() {
  curl -fsS -m 5 "$GATEWAY/healthz" | json '(d.get("status") == "ok" and d.get("redis") is True, d)'
}

gateway_metrics() {
  local body
  body=$(curl -fsS -m 5 "$GATEWAY/metrics") || return 1
  grep -q '^gw_circuit_state' <<<"$body" && echo "gw_* metrics exposed" || { echo "no gw_* metrics"; return 1; }
}

redis_ping() {
  local out
  out=$(docker compose exec -T redis redis-cli ping 2>&1) || { echo "$out"; return 1; }
  [ "$(tr -d '\r' <<<"$out")" = "PONG" ] && echo PONG || { echo "$out"; return 1; }
}

prometheus_targets() {
  curl -fsS -m 5 "$PROMETHEUS/api/v1/targets" | json '(lambda h: (h.get("gateway") == "up" and h.get("worker") == "up", h))({t["labels"]["job"]: t["health"] for t in d["data"]["activeTargets"]})'
}

grafana_health() {
  curl -fsS -m 5 "$GRAFANA/api/health" | json '(d.get("database") == "ok", "version " + d.get("version", "?"))'
}

grafana_dashboard() {
  curl -fsS -m 5 -u "$GF_USER:$GF_PASS" "$GRAFANA/api/dashboards/uid/llm-gateway" \
    | json '(d["dashboard"]["title"] == "Self-Healing LLM Gateway", "%s (%d panels, folder %s)" % (d["dashboard"]["title"], len(d["dashboard"]["panels"]), d["meta"].get("folderTitle")))'
}

if [ -z "$PY" ]; then echo "FAIL  no working python found"; exit 1; fi

check "gateway /healthz"              gateway_healthz
check "gateway /metrics"              gateway_metrics
check "redis ping"                    redis_ping
check "prometheus targets UP"         prometheus_targets
check "grafana /api/health"           grafana_health
check "grafana dashboard llm-gateway" grafana_dashboard

echo
if [ "$failures" -eq 0 ]; then
  echo "All checks passed. Dashboard: $GRAFANA/d/llm-gateway"
else
  echo "$failures check(s) failed."
  exit 1
fi
