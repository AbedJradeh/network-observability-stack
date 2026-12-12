#!/usr/bin/env bash
# Capture the provisioned Grafana dashboards as PNGs into docs/screenshots/.
# Needs: stack running with GRAFANA_ANONYMOUS=true (read-only Viewer), and a
# Chromium-family browser (chromium, google-chrome, or msedge) on PATH or CHROME=.
set -euo pipefail

GRAFANA_URL="${GRAFANA_URL:-http://127.0.0.1:${GRAFANA_PORT:-3000}}"
RANGE="${RANGE:-from=now-6h&to=now}"
OUT_DIR="$(cd "$(dirname "$0")/.." && pwd)/docs/screenshots"
WIDTH="${WIDTH:-1920}"
HEIGHT="${HEIGHT:-1600}"

find_browser() {
  if [[ -n "${CHROME:-}" ]]; then echo "$CHROME"; return; fi
  for b in chromium chromium-browser google-chrome google-chrome-stable msedge \
           "/c/Program Files (x86)/Microsoft/Edge/Application/msedge.exe" \
           "/c/Program Files/Google/Chrome/Application/chrome.exe"; do
    if command -v "$b" >/dev/null 2>&1 || [[ -x "$b" ]]; then echo "$b"; return; fi
  done
  return 1
}

BROWSER="$(find_browser)" || { echo "FAIL: no Chromium-family browser found; set CHROME=/path/to/browser" >&2; exit 1; }

# Anonymous Viewer must be on, otherwise every capture is the login page.
code="$(curl -s -o /dev/null -w '%{http_code}' "$GRAFANA_URL/api/dashboards/uid/netobs-network" || true)"
if [[ "$code" != "200" ]]; then
  echo "FAIL: $GRAFANA_URL/api/dashboards/uid/netobs-network returned HTTP $code." >&2
  echo "      Set GRAFANA_ANONYMOUS=true in .env, run 'docker compose up -d grafana', retry," >&2
  echo "      then set it back to false." >&2
  exit 1
fi

mkdir -p "$OUT_DIR"
# uid -> output file name
declare -A BOARDS=(
  [netobs-network]=network-overview
  [netobs-host]=host-runtime
  [netobs-stack]=stack-health
)

rc=0
for uid in "${!BOARDS[@]}"; do
  out="$OUT_DIR/${BOARDS[$uid]}.png"
  url="$GRAFANA_URL/d/$uid?kiosk&$RANGE"
  # virtual-time-budget lets panel queries finish before the frame is taken.
  if "$BROWSER" --headless=new --disable-gpu --hide-scrollbars --no-first-run \
       --window-size="$WIDTH,$HEIGHT" --virtual-time-budget=20000 \
       --screenshot="$out" "$url" >/dev/null 2>&1 && [[ -s "$out" ]]; then
    echo "ok   $out"
  else
    echo "FAIL $uid -> $out" >&2; rc=1
  fi
done
exit $rc
