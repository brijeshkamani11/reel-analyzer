#!/usr/bin/env bash
# Starts the Reel Analyzer MCP server (HTTP) and keeps it running. macOS / Linux / Docker.
#   ./start.sh              run under a supervisor (restarts it if it crashes)
#   ./start.sh --show-url   print the secret path to append to your public address
# Logs go to $REEL_ANALYZER_HOME/server.log (default ~/.reel-analyzer), or to stdout when
# REEL_LOG_STDOUT=1 (Docker).
set -u
cd "$(dirname "$0")"

DATA="${REEL_ANALYZER_HOME:-$HOME/.reel-analyzer}"
mkdir -p "$DATA"
LOG="$DATA/server.log"
UV="$(command -v uv || true)"
[ -z "$UV" ] && [ -x "$HOME/.local/bin/uv" ] && UV="$HOME/.local/bin/uv"
if [ -z "$UV" ]; then
  echo "uv not found. Install it: curl -LsSf https://astral.sh/uv/install.sh | sh" >&2
  exit 1
fi
export REEL_UV="$UV"  # lets the maintenance tool update yt-dlp
export HF_HUB_DISABLE_SYMLINKS_WARNING=1 PYTHONIOENCODING=utf-8

if [ "${1:-}" = "--show-url" ]; then
  exec "$UV" run --quiet python server.py --print-url
fi

stamp() { date +%Y-%m-%dT%H:%M:%S; }
note() { if [ -n "${REEL_LOG_STDOUT:-}" ]; then echo "$1"; else echo "$1" >> "$LOG"; fi; }
quick=0

# Supervisor: exit 0 -> stop; exit 3 -> planned restart (maintenance tool); else crash -> restart
# with backoff (5 s, 10 s, 20 s ... up to 5 min while it keeps crashing quickly).
while true; do
  "$UV" sync --quiet --frozen --no-dev >/dev/null 2>&1 || "$UV" sync --quiet --no-dev
  note "==== start $(stamp) ===="
  began=$(date +%s)
  if [ -n "${REEL_LOG_STDOUT:-}" ]; then
    "$UV" run --no-sync python server.py "$@"
  else
    "$UV" run --no-sync python server.py "$@" >> "$LOG" 2>&1
  fi
  code=$?
  note "==== exit $code at $(stamp) ===="
  [ "$code" -eq 0 ] && break
  if [ "$code" -eq 3 ]; then quick=0; sleep 2; continue; fi
  if [ $(( $(date +%s) - began )) -lt 60 ]; then quick=$((quick + 1)); else quick=0; fi
  n=$(( quick > 6 ? 6 : quick ))
  wait=$(( 5 * (1 << n) )); [ "$wait" -gt 300 ] && wait=300
  note "==== crashed; restarting in ${wait}s ===="
  sleep "$wait"
done
