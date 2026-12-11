#!/usr/bin/env bash
# Walks through every feature against a running gateway (default: the compose stack).
# Needs curl and python3.  Usage: scripts/demo.sh [BASE_URL]
set -euo pipefail
BASE="${1:-http://localhost:8000}"
ADMIN="${ADMIN_TOKEN:-dev-admin-token}"

step() { printf '\n\033[1;36m== %s\033[0m\n' "$*"; }
json() { python3 -c "import sys,json; d=json.load(sys.stdin); print($1)"; }
chat() {  # chat KEY BODY [extra curl args...]
  local key="$1" body="$2"; shift 2
  curl -s -D /tmp/gw_headers -o /tmp/gw_body "$BASE/v1/chat/completions" \
    -H "Authorization: Bearer $key" -H 'Content-Type: application/json' -d "$body" "$@"
  local status; status=$(head -1 /tmp/gw_headers | awk '{print $2}')
  local hdrs; hdrs=$(grep -iE '^x-(cache|gateway-provider|gateway-attempts|gateway-cost-usd|ratelimit-remaining-requests):' /tmp/gw_headers | tr -d '\r' | tr '\n' ' ')
  echo "HTTP $status  $hdrs"
}

step "Create an API key"
KEY=$(curl -s "$BASE/admin/keys" -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"demo","rpm_limit":1000,"monthly_budget_usd":5}' | json 'd["key"]')
echo "key: ${KEY:0:12}..."

step "Basic completion (OpenAI-compatible)"
chat "$KEY" '{"model":"mock","messages":[{"role":"user","content":"Hello gateway"}]}'
json 'd["choices"][0]["message"]["content"]' < /tmp/gw_body

step "Caching: the same temperature=0 request twice -> MISS then HIT"
BODY='{"model":"mock","temperature":0,"messages":[{"role":"user","content":"What is a circuit breaker?"}]}'
chat "$KEY" "$BODY"
chat "$KEY" "$BODY"

step "Failover: make mock-primary fail 100% of calls"
curl -s "$BASE/admin/providers/mock-primary/chaos" -H "Authorization: Bearer $ADMIN" \
  -H 'Content-Type: application/json' -d '{"failure_rate":1.0}' >/dev/null
for i in 1 2 3 4 5 6; do chat "$KEY" '{"model":"mock","messages":[{"role":"user","content":"failover test"}]}'; done
echo "(attempts=2 while the circuit is closed; after 5 failures it opens and attempts=1: primary is skipped)"
curl -s "$BASE/admin/providers" -H "Authorization: Bearer $ADMIN" | json '[(p["name"], p["circuit"]) for p in d["data"]]'

step "Recover: reset the circuit"
curl -s -X POST "$BASE/admin/providers/mock-primary/reset" -H "Authorization: Bearer $ADMIN"; echo
chat "$KEY" '{"model":"mock","messages":[{"role":"user","content":"back to normal"}]}'

step "Rate limiting: a 5 rpm key sends 8 requests"
SLOW=$(curl -s "$BASE/admin/keys" -H "Authorization: Bearer $ADMIN" -H 'Content-Type: application/json' \
  -d '{"name":"demo-slow","rpm_limit":5}' | json 'd["key"]')
for i in $(seq 1 8); do chat "$SLOW" '{"model":"mock","messages":[{"role":"user","content":"hi"}]}'; done

step "Usage and cost for the demo key"
sleep 1
curl -s "$BASE/v1/usage" -H "Authorization: Bearer $KEY" | python3 -m json.tool
