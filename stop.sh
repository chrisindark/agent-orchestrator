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
  --all      Also stop proxy.py (after the runner for graceful stops, immediately
             with --force/--no-wait).
  --force    Stop immediately (kills watchdog/runner.py and grandchild opencode
             processes; with --all, also the proxy). Next start.sh auto-recovers
             interrupted tasks and safely stashes their WIP changes.
  --no-wait  Request graceful stop and return immediately without waiting for
             the runner. With --all, the proxy is stopped now.

Watchdog/runner/proxy processes are discovered via PID files (validated against
their command line) and via pgrep, so orphaned processes are stopped even when
PID files are missing or stale.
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

live_pid() {
  [[ -n "${1:-}" ]] && kill -0 "$1" 2>/dev/null
}

collect_pids() {
  pgrep -f "$1" 2>/dev/null | sort -u || true
}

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

# Catch both the ./runner.sh launcher and the actual runner.py process, including
# directly started/orphaned instances that have no watchdog.pid/proxy.pid.
RUNNER_PIDS="$(
  {
    collect_pids "${DIR}/runner\.py"
    collect_pids '^\./runner\.sh$'
    collect_pids "^${DIR}/runner\.sh$"
  } | sort -u
)"

PROXY_PATTERN="uvicorn proxy:app.*--port ${PORT}([^0-9]|$)"
PROXY_PIDS="$(
  {
    for pid in $(collect_pids "$PROXY_PATTERN"); do
      if is_proxy_pid "$pid"; then echo "$pid"; fi
    done
    if [[ -f "$DIR/proxy.pid" ]]; then
      PROXY_PID_VALUE="$(read_pid_file "$DIR/proxy.pid")"
      if is_proxy_pid "$PROXY_PID_VALUE"; then
        echo "$PROXY_PID_VALUE"
      else
        rm -f "$DIR/proxy.pid"
      fi
    fi
  } | sort -u
)"

# Discover watchdogs via validated PID file and pgrep (covers orphan watchdogs
# whose PID file is missing/stale, even when no runner PID is present).
WATCHDOG_PIDS="$(
  {
    if [[ -f "$DIR/watchdog.pid" ]]; then
      CANDIDATE="$(read_pid_file "$DIR/watchdog.pid")"
      if is_watchdog_pid "$CANDIDATE"; then
        echo "$CANDIDATE"
      else
        rm -f "$DIR/watchdog.pid"
      fi
    fi
    for pid in $(pgrep -f "state/stop[.]requested" 2>/dev/null || true); do
      if is_watchdog_pid "$pid"; then echo "$pid"; fi
    done
  } | sort -u
)"
WATCHDOG_PID="$(printf '%s\n' "$WATCHDOG_PIDS" | head -n 1)"
WATCHDOG_COUNT=0
if [[ -n "$WATCHDOG_PIDS" ]]; then
  WATCHDOG_COUNT="$(printf '%s\n' "$WATCHDOG_PIDS" | wc -l | tr -d '[:space:]')"
fi

mkdir -p "$DIR/state"

if [[ -n "$WATCHDOG_PIDS" ]]; then
  touch "$STOP_SENTINEL"
  if [[ "$FORCE" -eq 1 ]]; then
    for pid in $WATCHDOG_PIDS; do kill_tree "$pid" TERM; done
    sleep 1
    for pid in $WATCHDOG_PIDS; do
      if kill -0 "$pid" 2>/dev/null; then
        kill_tree "$pid" KILL
      fi
    done
    rm -f "$DIR/watchdog.pid" "$STOP_SENTINEL"
    if [[ "$WATCHDOG_COUNT" -eq 1 ]]; then
      echo "[stop] Force-stopped watchdog (PID $WATCHDOG_PID) and its tree."
    else
      echo "[stop] Force-stopped watchdog PID(s): $(echo $WATCHDOG_PIDS) and their trees."
    fi
  elif [[ "$NO_WAIT" -eq 1 ]]; then
    if [[ "$WATCHDOG_COUNT" -eq 1 ]]; then
      echo "[stop] Graceful stop requested ($STOP_SENTINEL); watchdog (PID $WATCHDOG_PID) will exit after active repo task(s) finish."
    else
      echo "[stop] Graceful stop requested ($STOP_SENTINEL); watchdogs (PID(s): $(echo $WATCHDOG_PIDS)) will exit after active repo task(s) finish."
    fi
  else
    if [[ "$WATCHDOG_COUNT" -eq 1 ]]; then
      echo "[stop] Graceful stop requested. Waiting for watchdog (PID $WATCHDOG_PID) to finish all active repo task(s)..."
    else
      echo "[stop] Graceful stop requested. Waiting for watchdogs (PID(s): $(echo $WATCHDOG_PIDS)) to finish all active repo task(s)..."
    fi
    WAITED=0
    while true; do
      ALIVE=0
      for pid in $WATCHDOG_PIDS; do
        if kill -0 "$pid" 2>/dev/null; then ALIVE=1; break; fi
      done
      [[ "$ALIVE" -eq 0 ]] && break
      if (( WAITED > 0 && WAITED % 15 == 0 )); then
        LAST_LOG="$(tail -n 1 "$DIR/logs/runner.log" 2>/dev/null || echo '')"
        echo "[stop] Still waiting (${WAITED}s)... ${LAST_LOG}"
      fi
      sleep 1
      WAITED=$((WAITED + 1))
    done
    rm -f "$DIR/watchdog.pid" "$STOP_SENTINEL"
    echo "[stop] Watchdog exited cleanly after ${WAITED}s."
  fi
elif [[ -n "$RUNNER_PIDS" ]]; then
  # No live watchdog: runner was started directly or is orphaned. Handle it directly
  # instead of removing the sentinel and doing nothing.
  touch "$STOP_SENTINEL"
  if [[ "$FORCE" -eq 1 ]]; then
    for pid in $RUNNER_PIDS; do kill_tree "$pid" TERM; done
    sleep 1
    for pid in $RUNNER_PIDS; do kill_tree "$pid" KILL; done
    rm -f "$STOP_SENTINEL"
    echo "[stop] Force-stopped runner PID(s): $(echo $RUNNER_PIDS) and their children."
  elif [[ "$NO_WAIT" -eq 1 ]]; then
    echo "[stop] Graceful stop requested; runner PID(s) $(echo $RUNNER_PIDS) will exit at the next safe point. Returning now (no-wait; not an immediate kill)."
  else
    echo "[stop] Graceful stop requested. Waiting for runner PID(s) $(echo $RUNNER_PIDS) to finish..."
    WAITED=0
    while true; do
      ALIVE=0
      for pid in $RUNNER_PIDS; do
        if kill -0 "$pid" 2>/dev/null; then ALIVE=1; break; fi
      done
      [[ "$ALIVE" -eq 0 ]] && break
      if (( WAITED >= 1800 )); then
        echo "[stop] WARNING: runner still running after 1800s; use './stop.sh --force' to stop it immediately."
        break
      fi
      if (( WAITED > 0 && WAITED % 15 == 0 )); then
        LAST_LOG="$(tail -n 1 "$DIR/logs/runner.log" 2>/dev/null || echo '')"
        echo "[stop] Still waiting (${WAITED}s)... ${LAST_LOG}"
      fi
      sleep 1
      WAITED=$((WAITED + 1))
    done
    if [[ "${ALIVE:-0}" -eq 0 ]]; then rm -f "$STOP_SENTINEL"; fi
    echo "[stop] Runner stop wait finished after ${WAITED}s."
  fi
else
  echo "[stop] No runner process found (no live watchdog and no runner.py/runner.sh)."
fi

if [[ "$STOP_PROXY" -eq 1 ]]; then
  if [[ -n "$PROXY_PIDS" ]]; then
    if [[ "$FORCE" -eq 1 || "$NO_WAIT" -eq 1 ]]; then
      for pid in $PROXY_PIDS; do kill_tree "$pid" TERM; done
      sleep 1
      for pid in $PROXY_PIDS; do kill_tree "$pid" KILL; done
      rm -f "$DIR/proxy.pid"
      echo "[stop] Force/quick-stopped proxy PID(s): $(echo $PROXY_PIDS) and their children."
    else
      echo "[stop] Stopping proxy PID(s): $(echo $PROXY_PIDS)..."
      for pid in $PROXY_PIDS; do kill_tree "$pid" TERM; done
      WAITED=0
      while true; do
        ALIVE=0
        for pid in $PROXY_PIDS; do
          if kill -0 "$pid" 2>/dev/null; then ALIVE=1; break; fi
        done
        [[ "$ALIVE" -eq 0 ]] && break
        if (( WAITED >= 15 )); then
          for pid in $PROXY_PIDS; do kill_tree "$pid" KILL; done
          echo "[stop] Proxy did not exit in 15s; killed it."
          break
        fi
        sleep 1
        WAITED=$((WAITED + 1))
      done
      rm -f "$DIR/proxy.pid"
      echo "[stop] Proxy stopped after ${WAITED}s."
    fi
  else
    echo "[stop] No proxy process found (no live proxy.pid and no uvicorn proxy:app on port $PORT)."
  fi
else
  echo "[stop] Proxy left running (use './stop.sh --all' to stop it too)."
fi
