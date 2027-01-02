#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

usage() {
  cat <<'EOF'
Usage: ./status.sh [--brief|--json|-h|--help]

Flags:
  --brief     Concise default view (also the default when no flag is passed):
              proxy health summary (requests/success/429/retries/key cooldowns),
              process state, active guard/worker status, per-project queue
              counts, queue/state conflicts, config/worktree warnings, daily
              usage, repo hygiene, and the last 15 lines of logs/runner.log.
  --json      Machine-readable JSON report with the same sections plus raw
              proxy /health data.
  -h, --help  Show this help.

Sections (default/--brief):
  1. Proxy health summary (GET /health on 127.0.0.1:$PROXY_PORT, default 47821).
  2. Process state for watchdog/proxy/runner (PID files and/or real processes).
  3. Guard and per-project worker status.
  4. Per-project queue counts (pending/in_progress/blocked/done), state summary,
     queue/state conflicts, and enabled-project warnings.
  5. Daily model-call usage.
  6. Repo hygiene audit (leftover ao stashes/branches).
  7. Queue-versus-state reconcile summary (dry-run; fix with runner.py --reconcile).
  8. Last 15 lines of logs/runner.log.

See also: ./logs.sh --help (live log tailing), ./preview.sh --help (queues).
EOF
}

MODE="brief"
if [[ $# -gt 0 ]]; then
  while [[ $# -gt 0 ]]; do
    case "$1" in
      -h|--help) usage; exit 0 ;;
      --brief) MODE="brief" ;;
      --json) MODE="json" ;;
      *) echo "[status] Unknown option: $1 (use --help)" >&2; usage >&2; exit 2 ;;
    esac
    shift
  done
fi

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

read_pid_file() {
  local file="$1"
  [[ -f "$file" ]] || return 0
  tr -d '[:space:]' < "$file" 2>/dev/null || true
}

cmdline_of() {
  local pid="$1"
  [[ -n "$pid" ]] || return 0
  ps -ww -p "$pid" -o command= 2>/dev/null || true
}

is_watchdog_pid() {
  local pid="$1" cmd
  [[ -n "$pid" ]] || return 1
  cmd="$(cmdline_of "$pid")"
  [[ -n "$cmd" ]] || return 1
  [[ "$cmd" == *"state/stop.requested"* ]] || return 1
  [[ "$cmd" == *"logs/watchdog.log"* ]] || return 1
  [[ "$cmd" == *"$DIR"* ]] || return 1
  return 0
}

is_proxy_pid() {
  local pid="$1" cmd
  [[ -n "$pid" ]] || return 1
  cmd="$(cmdline_of "$pid")"
  [[ -n "$cmd" ]] || return 1
  printf '%s' "$cmd" | grep -Eq "uvicorn proxy:app.*--port ${PORT}([^0-9]|$)"
}

WATCHDOG_PIDS="$(
  {
    if [[ -f "$DIR/watchdog.pid" ]]; then
      CANDIDATE="$(read_pid_file "$DIR/watchdog.pid")"
      if is_watchdog_pid "$CANDIDATE"; then
        echo "$CANDIDATE"
      fi
    fi
    for pid in $(pgrep -f "state/stop[.]requested" 2>/dev/null || true); do
      if is_watchdog_pid "$pid"; then echo "$pid"; fi
    done
  } | sort -u
)"

PROXY_PIDS="$(
  {
    for pid in $(pgrep -f "uvicorn proxy:app.*--port ${PORT}([^0-9]|$)" 2>/dev/null || true); do
      if is_proxy_pid "$pid"; then echo "$pid"; fi
    done
    if [[ -f "$DIR/proxy.pid" ]]; then
      CANDIDATE="$(read_pid_file "$DIR/proxy.pid")"
      if is_proxy_pid "$CANDIDATE"; then echo "$CANDIDATE"; fi
    fi
  } | sort -u
)"

RUNNER_PIDS="$(
  {
    pgrep -f "${DIR}/runner\.py" 2>/dev/null || true
    pgrep -f '^\./runner\.sh$' 2>/dev/null || true
    pgrep -f "^${DIR}/runner\.sh$" 2>/dev/null || true
  } | sort -u
)"

flatten_pids() {
  printf '%s' "$1" | tr '\n' ' '
}

WATCHDOG_PIDS_ARG="$(flatten_pids "$WATCHDOG_PIDS")"
PROXY_PIDS_ARG="$(flatten_pids "$PROXY_PIDS")"
RUNNER_PIDS_ARG="$(flatten_pids "$RUNNER_PIDS")"

run_status_helper() {
  "$PY" "$DIR/preview.py" --status \
    --config "$DIR/projects.json" \
    --state "$DIR/state/state.json" \
    --logs-dir "$DIR/logs" \
    --proxy-url "http://127.0.0.1:${PORT}" \
    --watchdog-pids "$WATCHDOG_PIDS_ARG" \
    --proxy-pids "$PROXY_PIDS_ARG" \
    --runner-pids "$RUNNER_PIDS_ARG" \
    "$@"
}

if [[ -f "$DIR/preview.py" ]]; then
  if [[ "$MODE" == "json" ]]; then
    if run_status_helper --json; then
      exit 0
    fi
  else
    if run_status_helper --brief; then
      exit 0
    fi
  fi
fi

# Fallback when preview.py is unavailable (or failed): still report processes.
if [[ "$MODE" == "json" ]]; then
  "$PY" - "$WATCHDOG_PIDS_ARG" "$PROXY_PIDS_ARG" "$RUNNER_PIDS_ARG" <<'PY'
import json
import sys


def pids(raw):
    return [part for part in (raw or "").replace(",", " ").split() if part]


processes = {}
for name, raw in (
    ("watchdog", sys.argv[1]),
    ("proxy", sys.argv[2]),
    ("runner", sys.argv[3]),
):
    values = pids(raw)
    processes[name] = {"running": bool(values), "pids": values}
print(
    json.dumps(
        {
            "proxy": {"summary": {"running": False}, "health": None},
            "processes": processes,
            "status_helper": False,
        },
        indent=2,
    )
)
PY
else
  echo "=== PROCESSES ==="
  if [[ -n "$WATCHDOG_PIDS" ]]; then
    echo "watchdog: RUNNING (PID $(echo "$WATCHDOG_PIDS" | head -1))"
  else
    echo "watchdog: STOPPED"
  fi
  if [[ -n "$PROXY_PIDS" ]]; then
    echo "proxy: RUNNING (PID $(echo "$PROXY_PIDS" | head -1))"
  else
    echo "proxy: STOPPED"
  fi
  if [[ -n "$RUNNER_PIDS" ]]; then
    echo "runner: RUNNING (PID $(echo "$RUNNER_PIDS" | head -1))"
  else
    echo "runner: STOPPED"
  fi
fi
