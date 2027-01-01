#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"

usage() {
  cat <<'EOF'
Usage: ./start.sh [runner.py flags...]

Starts idempotently:
  1. proxy.py on 127.0.0.1:$PROXY_PORT (default 47821; from .env or environment)
     if GET /health is not already OK.
  2. A watchdog loop that runs runner.py with .venv/bin/python (fallback: python3)
     and relaunches it after unexpected exits (30s pause), unless
     state/stop.requested exists (see ./stop.sh) or runner exited with code 10
     (--max-tasks reached: intentional completion, watchdog exits too).

All arguments are passed through to runner.py, e.g.:
  ./start.sh --project echo-gate       Only run one project.
  ./start.sh --max-tasks 5             Stop cleanly after 5 tasks (exit 10).
  ./start.sh --max-parallel-repos 2    Process up to 2 repos concurrently.
  ./start.sh --once --no-push          Single pass without committing/pushing.

Run './runner.sh --help' for the full runner.py flag list.
See also: ./stop.sh --help, ./status.sh --help, ./logs.sh --help,
          ./preview.sh --help, ./plan.sh --help, ./cleanup.sh --help.
EOF
}

for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
  esac
done

mkdir -p "$DIR/logs" "$DIR/state"

env_get() {
  local key="$1" file="$DIR/.env" line
  [[ -f "$file" ]] || return 0
  line="$(grep -E "^[[:space:]]*${key}[[:space:]]*=" "$file" | tail -n 1 || true)"
  [[ -n "$line" ]] || return 0
  printf '%s' "${line#*=}" | tr -d '\r' | sed -e 's/^[[:space:]]*//' -e 's/[[:space:]]*$//' -e 's/^"//' -e 's/"$//' -e "s/^'//" -e "s/'$//"
}

if [[ -z "${PROXY_PORT:-}" ]]; then
  PROXY_PORT="$(env_get PROXY_PORT)"
fi
PORT="${PROXY_PORT:-47821}"

# 1. Start TokenRouter queue proxy if not already healthy
if ! curl -sf "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
  if [[ ! -x "$DIR/.venv/bin/uvicorn" ]]; then
    echo "[start] ERROR: $DIR/.venv/bin/uvicorn not found. Create .venv and install deps (see README)." >&2
    exit 1
  fi
  echo "[start] Starting TokenRouter queue proxy on 127.0.0.1:${PORT}..."
  nohup "$DIR/.venv/bin/uvicorn" proxy:app \
    --app-dir "$DIR" \
    --host 127.0.0.1 \
    --port "$PORT" \
    --no-access-log \
    >> "$DIR/logs/proxy.log" 2>&1 &
  echo $! > "$DIR/proxy.pid"
  PROXY_READY=0
  for _ in $(seq 1 15); do
    if curl -sf "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
      PROXY_READY=1
      echo "[start] Proxy is healthy (PID $(cat "$DIR/proxy.pid"))"
      break
    fi
    sleep 1
  done
  if [[ "$PROXY_READY" -eq 0 ]]; then
    echo "[start] ERROR: Proxy did not become healthy on 127.0.0.1:${PORT}. Check logs/proxy.log." >&2
    tail -n 20 "$DIR/logs/proxy.log" >&2 2>/dev/null || true
    exit 1
  fi
else
  echo "[start] Proxy already running on 127.0.0.1:${PORT}"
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
    runner_py="$1/.venv/bin/python"
    [[ -x "$runner_py" ]] || runner_py="python3"
    echo "[watchdog] $(date -Iseconds) starting runner.py ${*:2}" >> "$1/logs/watchdog.log"
    runner_rc=0
    AO_NO_STDOUT_LOG=1 "$runner_py" "$1/runner.py" "${@:2}" >> "$1/logs/watchdog.log" 2>&1 || runner_rc=$?
    if [[ "$runner_rc" -eq 10 ]]; then
      echo "[watchdog] $(date -Iseconds) runner hit max_tasks_per_run (exit 10); exiting watchdog cleanly." >> "$1/logs/watchdog.log"
      break
    fi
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
