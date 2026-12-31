#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
STOP_SENTINEL="$DIR/state/stop.requested"

STOP_PROXY=0
FORCE=0
NO_WAIT=0

for arg in "$@"; do
  case "$arg" in
    --all) STOP_PROXY=1 ;;
    --force|--now) FORCE=1 ;;
    --no-wait) NO_WAIT=1 ;;
    -h|--help)
      cat <<'EOF'
Usage: stop.sh [--all] [--force|--now] [--no-wait]

Default (graceful): creates state/stop.requested and waits for runner.py to
finish all active repo task(s) cleanly before exiting.
  --all      Also stop proxy.py once the watchdog has stopped.
  --force    Stop immediately (kills watchdog, runner.py, and grandchild opencode
             processes). Next start.sh auto-recovers interrupted tasks and
             safely stashes their WIP changes.
  --no-wait  Request graceful stop and return immediately without waiting.
EOF
      exit 0
      ;;
    *)
      echo "[stop] Unknown option: $arg (use --help)" >&2
      exit 2
      ;;
  esac
done

kill_tree() {
  local pid="$1"
  local sig="${2:-TERM}"
  local child
  for child in $(pgrep -P "$pid" 2>/dev/null || true); do
    kill_tree "$child" "$sig"
  done
  kill "-$sig" "$pid" 2>/dev/null || true
}

mkdir -p "$DIR/state"

if [[ -f "$DIR/watchdog.pid" ]]; then
  PID="$(cat "$DIR/watchdog.pid")"
  if kill -0 "$PID" 2>/dev/null; then
    touch "$STOP_SENTINEL"
    if [[ "$FORCE" -eq 1 ]]; then
      kill_tree "$PID" TERM
      sleep 1
      if kill -0 "$PID" 2>/dev/null; then
        kill_tree "$PID" KILL
      fi
      rm -f "$DIR/watchdog.pid" "$STOP_SENTINEL"
      echo "[stop] Force-stopped watchdog + runner + child opencode processes (PID $PID)."
      echo "[stop] Next ./start.sh will reset interrupted queue items and safely stash any interrupted WIP."
    elif [[ "$NO_WAIT" -eq 1 ]]; then
      echo "[stop] Graceful stop requested ($STOP_SENTINEL). Watchdog (PID $PID) will exit after all active repo task(s) finish."
      if [[ "$STOP_PROXY" -eq 1 ]]; then
        echo "[stop] Note: proxy left running because --no-wait was used; run './stop.sh --all' once watchdog exits."
      fi
      exit 0
    else
      echo "[stop] Graceful stop requested. Waiting for watchdog (PID $PID) to finish all active repo task(s)..."
      WAITED=0
      while kill -0 "$PID" 2>/dev/null; do
        if (( WAITED > 0 && WAITED % 15 == 0 )); then
          LAST_LOG="$(tail -n 1 "$DIR/logs/runner.log" 2>/dev/null || echo '')"
          echo "[stop] Still waiting (${WAITED}s)... ${LAST_LOG}"
        fi
        sleep 2
        WAITED=$((WAITED + 2))
      done
      rm -f "$DIR/watchdog.pid" "$STOP_SENTINEL"
      echo "[stop] Watchdog exited cleanly after ${WAITED}s."
    fi
  else
    rm -f "$DIR/watchdog.pid" "$STOP_SENTINEL"
    echo "[stop] Watchdog was already stopped (removed stale PID file)."
  fi
else
  rm -f "$STOP_SENTINEL"
  echo "[stop] No watchdog.pid found."
fi

if [[ "$STOP_PROXY" -eq 1 && -f "$DIR/proxy.pid" ]]; then
  PPID_VAL="$(cat "$DIR/proxy.pid")"
  if kill -0 "$PPID_VAL" 2>/dev/null; then
    kill -TERM "$PPID_VAL" 2>/dev/null || true
    for _ in $(seq 1 20); do
      if ! kill -0 "$PPID_VAL" 2>/dev/null; then
        break
      fi
      sleep 0.25
    done
    if kill -0 "$PPID_VAL" 2>/dev/null; then
      kill -KILL "$PPID_VAL" 2>/dev/null || true
    fi
    echo "[stop] Stopped proxy (PID $PPID_VAL)"
  fi
  rm -f "$DIR/proxy.pid"
elif [[ "$STOP_PROXY" -eq 0 ]]; then
  echo "[stop] Proxy left running (use './stop.sh --all' to stop it too)."
fi
