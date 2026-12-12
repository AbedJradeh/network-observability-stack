#!/usr/bin/env bash
# End-to-end smoke test for a running stack:  docker compose up -d && ./scripts/smoke-test.sh
# Checks: every service healthy, each data path has written series to VictoriaMetrics,
# Grafana provisioned the datasource + dashboards, and a synthetic alert travels
# Alertmanager -> telegram-dispatcher (dry-run or real Telegram).
set -euo pipefail
cd "$(dirname "$0")/.."
set -a; [ -f .env ] && . ./.env; set +a

VM="http://127.0.0.1:${VM_PORT:-8428}"
AM="http://127.0.0.1:${ALERTMANAGER_PORT:-9093}"
GF="http://127.0.0.1:${GRAFANA_PORT:-3000}"
GF_AUTH="${GRAFANA_ADMIN_USER:-admin}:${GRAFANA_ADMIN_PASSWORD:?GRAFANA_ADMIN_PASSWORD not set}"
fail=0
ok()   { printf '  \033[32mPASS\033[0m %s\n' "$*"; }
# In GitHub Actions every failure also becomes an annotation (readable without log access).
annotate() { if [ -n "${GITHUB_ACTIONS:-}" ]; then echo "::error title=smoke-test::$*"; fi; }
warn() { printf '  \033[33mWARN\033[0m %s\n' "$*"; if [ -n "${GITHUB_ACTIONS:-}" ]; then echo "::warning title=smoke-test::$*"; fi; }
bad()  { printf '  \033[31mFAIL\033[0m %s\n' "$*"; annotate "$*"; fail=1; }
trap 'annotate "line $LINENO exited $?: ${BASH_COMMAND%%$'"'"'\n'"'"'*}"' ERR

series() {  # number of series returned by an instant query
  curl -fsS --get "$VM/api/v1/query" --data-urlencode "query=$1" \
    | python -c 'import json,sys; print(len(json.load(sys.stdin)["data"]["result"]))'
}

wait_for() {  # wait_for <desc> <seconds> <cmd...>
  local desc=$1 t=$2; shift 2
  for _ in $(seq "$t"); do "$@" >/dev/null 2>&1 && { ok "$desc"; return; }; sleep 1; done
  bad "$desc (timeout ${t}s)"
}

echo "== services"
wait_for "victoriametrics /health" 60 curl -fsS "$VM/health"
wait_for "alertmanager ready"      60 curl -fsS "$AM/-/ready"
wait_for "grafana api/health"      90 curl -fsS "$GF/api/health"
wait_for "dispatcher healthy"      60 sh -c '[ "$(docker inspect -f "{{.State.Health.Status}}" "$(docker compose ps -q telegram-dispatcher)")" = healthy ]'

echo "== data paths (allow ~60s after first start)"
check_series() {  # check_series <desc> <query> <min>
  local n=0
  for _ in $(seq 60); do n=$(series "$2" 2>/dev/null || echo 0); [ "$n" -ge "$3" ] && break; sleep 2; done
  [ "$n" -ge "$3" ] && ok "$1 ($n series)" || bad "$1 (got $n, want >= $3)"
}
check_series "blackbox ICMP via vmagent"   'probe_success{job="blackbox_icmp"}' 4
check_series "blackbox HTTP/DNS/TCP"       'probe_success{job=~"blackbox_(http|dns|tcp)"}' 8
check_series "telegraf multi-echo ping"    'ping_percent_packet_loss' 4
# Every ping field the dashboards and latency alert query, under the exact exported name.
# RTT fields exist only for targets that answer, and some networks (GitHub-hosted runners
# among them) drop outbound ICMP. So the names are asserted against loopback, which always
# answers, using the shipped [[inputs.ping]] options.
ping_fields="average_response_ms standard_deviation_ms percentile50_ms percentile95_ms"
if ! lo=$(docker compose exec -T telegraf sh -c '
    sed "/inputs.ping/,/method/ s/urls = .*/urls = [\"127.0.0.1\"]/" /etc/telegraf/telegraf.conf > /tmp/loopback.conf &&
    telegraf --config /tmp/loopback.conf --input-filter ping --test' 2>&1); then
  bad "loopback ping run failed: $(printf '%s' "$lo" | tail -n 1)"
fi
for f in $ping_fields; do
  if grep -q "url=127\.0\.0\.1.*[ ,]$f=" <<<"$lo"; then ok "ping exports $f"; else bad "ping does not export $f"; fi
done
# Live series: require them for every internet target that is currently answering.
up=$(series 'ping_percent_packet_loss < 100')
if [ "$up" -gt 0 ]; then
  for f in $ping_fields; do check_series "telegraf ping_$f" "ping_$f" "$up"; done
  check_series "p95 RTT recording rule" 'target:rtt_ms:p95_avg5m' "$up"
else
  warn "no internet target answers ICMP from this network; live RTT series not checked"
fi
check_series "telegraf host runtime"       'system_uptime' 1
check_series "stack self-scrape up==1"     'up{job="stack"} == 1' 7
check_series "vmalert recording rules"     'target:packet_loss:pct_avg5m' 1

echo "== grafana provisioning"
ds=$(curl -fsS -u "$GF_AUTH" "$GF/api/datasources/uid/vm/health" | python -c 'import json,sys;print(json.load(sys.stdin).get("status"))' || true)
[ "$ds" = "OK" ] && ok "datasource vm healthy" || bad "datasource vm health: $ds"
nd=$(curl -fsS -u "$GF_AUTH" "$GF/api/search?tag=netobs" | python -c 'import json,sys;print(len(json.load(sys.stdin)))')
[ "$nd" -ge 3 ] && ok "dashboards provisioned ($nd)" || bad "dashboards provisioned: $nd"

echo "== alert path"
before=$(docker compose exec -T telegram-dispatcher python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:9087/metrics').read().decode())" \
         | awk '/^dispatcher_webhooks_received_total/{print $2}')
before=${before:-0}
now=$(date -u +%Y-%m-%dT%H:%M:%SZ)
curl -fsS -XPOST "$AM/api/v2/alerts" -H 'Content-Type: application/json' -d "[{
  \"labels\": {\"alertname\": \"SmokeTest\", \"severity\": \"info\", \"target\": \"smoke-$$\"},
  \"annotations\": {\"summary\": \"End-to-end alert path check\"},
  \"startsAt\": \"$now\"}]" >/dev/null
# group_wait is 30s
after=$before
for _ in $(seq 60); do
  after=$(docker compose exec -T telegram-dispatcher python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:9087/metrics').read().decode())" \
          | awk '/^dispatcher_webhooks_received_total/{print $2}')
  after=${after:-0}; [ "$after" -gt "$before" ] && break; sleep 1
done
[ "$after" -gt "$before" ] && ok "Alertmanager -> dispatcher delivered ($before -> $after)" || bad "alert never reached dispatcher"
docker compose logs --since 2m telegram-dispatcher | grep -qE "DRY-RUN|SmokeTest" && ok "dispatcher rendered/sent SmokeTest" \
  || echo "  info: real Telegram mode; check the chat for the SmokeTest message"

echo
[ $fail -eq 0 ] && echo "ALL CHECKS PASSED" || { echo "SOME CHECKS FAILED"; exit 1; }
