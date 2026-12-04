#!/usr/bin/env bash
# Fault injection from the command line: a wrapper around the gateway's /admin/chaos API.
# Reads ADMIN_KEY from .env. Set GATEWAY to target another gateway (default http://localhost:8000).
#
#   ./scripts/chaos.sh break <provider> [duration_s]         100% server_error
#   ./scripts/chaos.sh slow <provider> <latency_ms> [dur_s]  latency only, no errors
#   ./scripts/chaos.sh ratelimit <provider> <rate> [dur_s]   <rate> (0..1) of calls get rate_limit
#   ./scripts/chaos.sh fail <provider> <rate> <error_type> [latency_ms] [dur_s]   anything else
#   ./scripts/chaos.sh clear <provider|all>
#   ./scripts/chaos.sh status
#
# error_type: rate_limit | timeout | server_error | connection | auth | content_filter
# Without duration_s, chaos stays until cleared.

set -euo pipefail
cd "$(dirname "$0")/.."

GATEWAY=${GATEWAY:-http://localhost:8000}
ADMIN_KEY=$(grep '^ADMIN_KEY=' .env 2>/dev/null | cut -d= -f2- | tr -d '\r' || true)
[ -n "$ADMIN_KEY" ] || { echo "ADMIN_KEY is not set in .env" >&2; exit 1; }

PY=""
for candidate in .venv/Scripts/python .venv/bin/python python3 python; do
  if "$candidate" -c "" >/dev/null 2>&1; then PY=$candidate; break; fi
done

usage() { sed -n '2,13p' "$0" | sed 's/^# \{0,1\}//'; exit 1; }

pretty() { if [ -n "$PY" ]; then "$PY" -m json.tool; else cat; echo; fi; }

api() {  # api METHOD PATH [JSON]
  local args=(-sS -X "$1" -H "X-Admin-Key: $ADMIN_KEY" -w '\n%{http_code}')
  [ $# -ge 3 ] && args+=(-H "Content-Type: application/json" -d "$3")
  local out code
  out=$(curl "${args[@]}" "$GATEWAY$2") || { echo "gateway not reachable at $GATEWAY" >&2; exit 1; }
  code=${out##*$'\n'}
  out=${out%$'\n'*}
  printf '%s' "$out" | pretty
  [ "${code:0:1}" = "2" ] || { echo "HTTP $code" >&2; exit 1; }
}

set_chaos() {  # set_chaos provider rate type latency [duration]
  local body="{\"error_rate\": $2, \"error_type\": \"$3\", \"latency_ms\": $4"
  [ -n "${5:-}" ] && body+=", \"duration_s\": $5"
  api POST "/admin/chaos/$1" "$body}"
}

cmd=${1:-}; shift || true
case "$cmd" in
  break)     [ $# -ge 1 ] || usage; set_chaos "$1" 1.0 server_error 0 "${2:-}" ;;
  slow)      [ $# -ge 2 ] || usage; set_chaos "$1" 0 server_error "$2" "${3:-}" ;;
  ratelimit) [ $# -ge 2 ] || usage; set_chaos "$1" "$2" rate_limit 0 "${3:-}" ;;
  fail)      [ $# -ge 3 ] || usage; set_chaos "$1" "$2" "$3" "${4:-0}" "${5:-}" ;;
  clear)
    [ $# -ge 1 ] || usage
    if [ "$1" = all ]; then
      for p in $(curl -sS -H "X-Admin-Key: $ADMIN_KEY" "$GATEWAY/admin/chaos" \
                 | "$PY" -c "import json,sys; print(' '.join(json.load(sys.stdin)))"); do
        api DELETE "/admin/chaos/$p"
      done
    else
      api DELETE "/admin/chaos/$1"
    fi ;;
  status)    api GET /admin/chaos ;;
  *)         usage ;;
esac
