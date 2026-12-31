#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
mkdir -p "$DIR/logs" "$DIR/state"

# 1. Start TokenRouter queue proxy if not already healthy
if ! curl -sf http://127.0.0.1:${PROXY_PORT:-47821}/health >/dev/null 2>&1; then
  echo "[start] Starting TokenRouter queue proxy on 127.0.0.1:${PROXY_PORT:-47821}..."
  nohup "$DIR/.venv/bin/uvicorn" proxy:app \
    --app-dir "$DIR" \
    --host 127.0.0.1 \
    --port "${PROXY_PORT:-47821}" \
    >> "$DIR/logs/proxy.log" 2>&1 &
  echo $! > "$DIR/proxy.pid"
  for _ in $(seq 1 15); do
    if curl -sf http://127.0.0.1:${PROXY_PORT:-47821}/health >/dev/null 2>&1; then
      echo "[start] Proxy is healthy (PID $(cat "$DIR/proxy.pid"))"
      break
    fi
    sleep 1
  done
else
  echo "[start] Proxy already running on 127.0.0.1:${PROXY_PORT:-47821}"
fi

# 2. Start watchdog loop for runner.py (pass through optional args, e.g. --project echo-gate)
if [[ -f "$DIR/watchdog.pid" ]] && kill -0 "$(cat "$DIR/watchdog.pid")" 2>/dev/null; then
  echo "[start] Watchdog already running (PID $(cat "$DIR/watchdog.pid"))"
  exit 0
fi

# Clear any prior graceful-stop sentinel before launching
rm -f "$DIR/state/stop.requested"

nohup bash -c '
  while true; do
    if [[ -f "$1/state/stop.requested" ]]; then
      echo "[watchdog] $(date -Iseconds) stop requested; exiting cleanly." >> "$1/logs/watchdog.log"
      rm -f "$1/state/stop.requested"
      break
    fi
    echo "[watchdog] $(date -Iseconds) starting runner.py ${*:2}" >> "$1/logs/watchdog.log"
    python3 "$1/runner.py" "${@:2}" >> "$1/logs/watchdog.log" 2>&1 || true
    if [[ -f "$1/state/stop.requested" ]]; then
      echo "[watchdog] $(date -Iseconds) runner stopped gracefully; exiting watchdog." >> "$1/logs/watchdog.log"
      rm -f "$1/state/stop.requested"
      break
    fi
    echo "[watchdog] $(date -Iseconds) runner exited; restarting in 30s..." >> "$1/logs/watchdog.log"
    sleep 30
  done
' _ "$DIR" "$@" >/dev/null 2>&1 &
echo $! > "$DIR/watchdog.pid"
echo "[start] Watchdog started (PID $(cat "$DIR/watchdog.pid")). Check status with: $DIR/status.sh"
