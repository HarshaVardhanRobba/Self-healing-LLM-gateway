#!/usr/bin/env bash
# One benchmark run: steady load, a provider outage in the middle, then recovery.
#
#   ./scripts/chaos_demo.sh                          # errors variant, self-healing gateway
#   ./scripts/chaos_demo.sh --failover false         # same outage, single-provider baseline
#   ./scripts/chaos_demo.sh --variant latency        # 12 s latency instead of errors
#
# Timeline (defaults): load at 5 req/s for 600 s; healthy for 120 s; then PROVIDER gets
# 100% server_error (or 12 s latency) for 180 s; then chaos is cleared and load continues.
#
# Options: --variant errors|latency  --failover true|false  --provider nvidia_nim (or a list: openai,gemini)
#          --request-class fast  --rps 5  --total 600  --healthy 120  --outage 180  --latency-ms 12000
#
# Results go to bench/<utc-time>-<variant>-<mode>-<rps>rps/: requests.jsonl, phases.json, gateway.log,
# loadgen.log and summary.json (from scripts/bench_report.py).

set -euo pipefail
cd "$(dirname "$0")/.."

VARIANT=errors FAILOVER=true PROVIDER=nvidia_nim CLASS=fast RPS=5 TOTAL=600 HEALTHY=120 OUTAGE=180 LATENCY_MS=12000
while [ $# -gt 0 ]; do
  case "$1" in
    --variant) VARIANT=$2 ;;        --failover) FAILOVER=$2 ;;   --provider) PROVIDER=$2 ;;
    --request-class) CLASS=$2 ;;    --rps) RPS=$2 ;;             --total) TOTAL=$2 ;;
    --healthy) HEALTHY=$2 ;;        --outage) OUTAGE=$2 ;;       --latency-ms) LATENCY_MS=$2 ;;
    -h|--help) sed -n '2,16p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
    *) echo "unknown option $1" >&2; exit 1 ;;
  esac
  shift 2
done
case "$VARIANT" in errors|latency) ;; *) echo "--variant must be errors or latency" >&2; exit 1 ;; esac
case "$FAILOVER" in true|false) ;; *) echo "--failover must be true or false" >&2; exit 1 ;; esac
[ $((HEALTHY + OUTAGE)) -lt "$TOTAL" ] || { echo "healthy + outage must be shorter than total" >&2; exit 1; }

PY=""
for candidate in .venv/Scripts/python .venv/bin/python python3 python; do
  if "$candidate" -c "import httpx, dotenv" >/dev/null 2>&1; then PY=$candidate; break; fi
done
[ -n "$PY" ] || { echo "need a python with httpx and python-dotenv (the project venv)" >&2; exit 1; }

MODE=$([ "$FAILOVER" = true ] && echo gateway || echo baseline)
OUT="bench/$(date -u +%Y%m%dT%H%M%SZ)-$VARIANT-$MODE-${RPS}rps"
[ "$PROVIDER" = nvidia_nim ] || OUT="$OUT-${PROVIDER//,/+}"
mkdir -p "$OUT"
now() { "$PY" -c "import time; print(f'{time.time():.3f}')"; }
log() { echo "[$(date -u +%H:%M:%S)] $*"; }

ADMIN_KEY=$(grep '^ADMIN_KEY=' .env | cut -d= -f2- | tr -d '\r')
admin() { curl -fsS -o /dev/null -X "$1" -H "X-Admin-Key: $ADMIN_KEY" "http://localhost:8000$2"; }

# 1. Gateway and worker in the requested mode (compose recreates them if the setting changed).
log "mode: $MODE (FAILOVER_ENABLED=$FAILOVER), variant: $VARIANT, provider: $PROVIDER, class: $CLASS"
FAILOVER_ENABLED=$FAILOVER docker compose up -d gateway worker >/dev/null 2>&1
for _ in $(seq 1 60); do
  [ "$(docker inspect -f '{{.State.Health.Status}}' litellm-gateway-1 2>/dev/null)" = healthy ] && break
  sleep 2
done
actual=$(docker compose exec -T gateway python -c "from gateway import config; print(str(config.FAILOVER_ENABLED).lower())" | tr -d '\r')
[ "$actual" = "$FAILOVER" ] || { echo "gateway has FAILOVER_ENABLED=$actual, expected $FAILOVER" >&2; exit 1; }

# 2. Clean slate: no chaos, every breaker closed (reset also forgets earlier failures).
bash scripts/chaos.sh clear all >/dev/null
for p in $(docker compose exec -T gateway python -c "from gateway.config import PROVIDERS; print(' '.join(PROVIDERS))" | tr -d '\r'); do
  admin POST "/admin/breakers/$p/reset"
done

# 3. Load in the background, outage in the middle.
T_START=$(now)
START_ISO=$(date -u +%Y-%m-%dT%H:%M:%SZ)
"$PY" scripts/loadgen.py --rps "$RPS" --seconds "$TOTAL" --request-class "$CLASS" \
  --feature "bench-$VARIANT-$MODE" --out "$OUT/requests.jsonl" > "$OUT/loadgen.log" 2>&1 &
LOADGEN=$!
trap 'kill $LOADGEN 2>/dev/null || true; bash scripts/chaos.sh clear all >/dev/null 2>&1 || true' EXIT
log "load started ($RPS req/s for ${TOTAL}s), healthy for ${HEALTHY}s"

sleep "$HEALTHY"
T_OUTAGE=$(now)
for p in ${PROVIDER//,/ }; do
  if [ "$VARIANT" = errors ]; then
    bash scripts/chaos.sh break "$p" >/dev/null
  else
    bash scripts/chaos.sh slow "$p" "$LATENCY_MS" >/dev/null
  fi
done
if [ "$VARIANT" = errors ]; then
  log "outage: $PROVIDER 100% server_error for ${OUTAGE}s"
else
  log "outage: $PROVIDER +${LATENCY_MS}ms latency for ${OUTAGE}s"
fi

sleep "$OUTAGE"
for p in ${PROVIDER//,/ }; do bash scripts/chaos.sh clear "$p" >/dev/null; done
T_CLEAR=$(now)
log "cleared; load continues for $((TOTAL - HEALTHY - OUTAGE))s"

wait $LOADGEN
trap - EXIT
T_END=$(now)

cat > "$OUT/phases.json" <<EOF
{"variant": "$VARIANT", "mode": "$MODE", "failover_enabled": $FAILOVER, "provider": "$PROVIDER",
 "request_class": "$CLASS", "rps": $RPS, "start": $T_START, "outage_start": $T_OUTAGE,
 "outage_end": $T_CLEAR, "end": $T_END}
EOF
docker compose logs -t --no-log-prefix --since "$START_ISO" gateway > "$OUT/gateway.log" 2>&1 || true

log "done: $OUT"
"$PY" scripts/bench_report.py "$OUT"
