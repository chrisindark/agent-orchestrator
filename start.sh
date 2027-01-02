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
     and relaunches it after unexpected nonzero exits. Restarts use exponential
     backoff (base 30s, capped 300s) and stop after 5 consecutive failures
     (override with AO_WATCHDOG_RETRY_BASE_SEC, AO_WATCHDOG_RETRY_MAX_SEC,
     AO_WATCHDOG_MAX_RETRIES, AO_WATCHDOG_HEALTHY_RUN_SEC). The watchdog exits
     cleanly when state/stop.requested exists, when runner.py exits 0 (clean
     completion), or when it exits 10 (--max-tasks reached).

One-shot flags (--once, --dry-run, --stats, --prune-logs, --requeue, --reconcile)
run runner.py once in the foreground and exit with its exit code; no watchdog
is started (and an already-running watchdog must be stopped first).

All other arguments are passed through to runner.py, e.g.:
  ./start.sh --project echo-gate       Only run one project.
  ./start.sh --max-tasks 5             Stop cleanly after 5 tasks (exit 10).
  ./start.sh --max-parallel-repos 2    Process up to 2 repos concurrently.
  ./start.sh --once --no-push          Single foreground pass, then exit.

Run './runner.sh --help' for the full runner.py flag list.
See also: ./stop.sh --help, ./status.sh --help, ./logs.sh --help,
          ./preview.sh --help, ./plan.sh --help, ./cleanup.sh --help.
EOF
}

ONE_SHOT=0
ONE_SHOT_FLAG=""
ONE_SHOT_NO_PROXY=0
HAS_ONCE=0
for arg in "$@"; do
  case "$arg" in
    -h|--help) usage; exit 0 ;;
    --once)
      ONE_SHOT=1
      HAS_ONCE=1
      [[ -n "$ONE_SHOT_FLAG" ]] || ONE_SHOT_FLAG="$arg"
      ;;
    --dry-run|--stats|--prune-logs|--requeue|--requeue=*|--reconcile)
      ONE_SHOT=1
      ONE_SHOT_NO_PROXY=1
      [[ -n "$ONE_SHOT_FLAG" ]] || ONE_SHOT_FLAG="$arg"
      ;;
  esac
done
ONE_SHOT_NEEDS_PROXY=0
if [[ "$ONE_SHOT" -eq 1 && "$HAS_ONCE" -eq 1 && "$ONE_SHOT_NO_PROXY" -eq 0 ]]; then
  ONE_SHOT_NEEDS_PROXY=1
fi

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

list_watchdog_pids() {
  local pid
  {
    if [[ -f "$DIR/watchdog.pid" ]]; then
      pid="$(read_pid_file "$DIR/watchdog.pid")"
      if is_watchdog_pid "$pid"; then printf '%s\n' "$pid"; fi
    fi
    for pid in $(pgrep -f "state/stop[.]requested" 2>/dev/null || true); do
      if is_watchdog_pid "$pid"; then printf '%s\n' "$pid"; fi
    done
  } | sort -u
}

list_proxy_pids() {
  local pid
  {
    for pid in $(pgrep -f "uvicorn proxy:app.*--port ${PORT}([^0-9]|$)" 2>/dev/null || true); do
      if is_proxy_pid "$pid"; then printf '%s\n' "$pid"; fi
    done
    if [[ -f "$DIR/proxy.pid" ]]; then
      pid="$(read_pid_file "$DIR/proxy.pid")"
      if is_proxy_pid "$pid"; then printf '%s\n' "$pid"; fi
    fi
  } | sort -u
}

runner_lock_held() {
  local py="$DIR/.venv/bin/python" lock="$DIR/state/runner.lock"
  [[ -f "$lock" ]] || return 1
  [[ -x "$py" ]] || py="python3"
  command -v "$py" >/dev/null 2>&1 || return 1
  "$py" - "$lock" <<'PY' 2>/dev/null
import fcntl
import sys

try:
    fh = open(sys.argv[1], "a+", encoding="utf-8")
    fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit(0)
except OSError:
    sys.exit(1)
sys.exit(1)
PY
}

# Remove stale PID files that point at unrelated/reused PIDs.
if [[ -f "$DIR/proxy.pid" ]]; then
  PROXY_PID_FILE_VALUE="$(read_pid_file "$DIR/proxy.pid")"
  if ! is_proxy_pid "$PROXY_PID_FILE_VALUE"; then
    echo "[start] Removing stale proxy.pid (PID ${PROXY_PID_FILE_VALUE:-empty} is not the proxy)."
    rm -f "$DIR/proxy.pid"
  fi
fi
if [[ -f "$DIR/watchdog.pid" ]]; then
  WATCHDOG_PID_FILE_VALUE="$(read_pid_file "$DIR/watchdog.pid")"
  if ! is_watchdog_pid "$WATCHDOG_PID_FILE_VALUE"; then
    echo "[start] Removing stale watchdog.pid (PID ${WATCHDOG_PID_FILE_VALUE:-empty} is not a watchdog)."
    rm -f "$DIR/watchdog.pid"
  fi
fi

# 1. Start TokenRouter queue proxy if not already healthy.
# One-shot flags that do not need the proxy (--stats, --prune-logs, --requeue,
# --reconcile, --dry-run) skip proxy startup entirely.
if [[ "$ONE_SHOT" -eq 1 && "$ONE_SHOT_NEEDS_PROXY" -eq 0 ]]; then
  :
elif ! curl -sf "http://127.0.0.1:${PORT}/health" >/dev/null 2>&1; then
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
  if [[ ! -f "$DIR/proxy.pid" ]]; then
    PROXY_PID_FOUND="$(list_proxy_pids | head -n 1)"
    if [[ -n "$PROXY_PID_FOUND" ]]; then
      echo "$PROXY_PID_FOUND" > "$DIR/proxy.pid"
    fi
  fi
fi

# Discover any existing watchdog via PID file or pgrep (even if watchdog.pid is missing).
WATCHDOG_PIDS="$(list_watchdog_pids | tr '\n' ' ')"
WATCHDOG_PIDS="${WATCHDOG_PIDS# }"
WATCHDOG_PIDS="${WATCHDOG_PIDS% }"
FIRST_WATCHDOG_PID="${WATCHDOG_PIDS%% *}"

# One-shot flags run once in the foreground; never start/loop a watchdog for them.
if [[ "$ONE_SHOT" -eq 1 ]]; then
  if [[ -n "$WATCHDOG_PIDS" ]]; then
    echo "[start] ERROR: one-shot ${ONE_SHOT_FLAG} cannot be combined with the running watchdog (PID(s): ${WATCHDOG_PIDS}). Stop it first with ./stop.sh." >&2
    exit 1
  fi
  runner_py="$DIR/.venv/bin/python"
  [[ -x "$runner_py" ]] || runner_py="python3"
  echo "[start] One-shot ${ONE_SHOT_FLAG} detected; running runner.py once (no watchdog)."
  set +e
  "$runner_py" "$DIR/runner.py" "$@"
  RC=$?
  set -e
  exit "$RC"
fi

# 2. Start watchdog loop for runner.py (pass through optional args, e.g. --project echo-gate)
if [[ -n "$WATCHDOG_PIDS" ]]; then
  if [[ ! -f "$DIR/watchdog.pid" || -z "$(read_pid_file "$DIR/watchdog.pid")" ]]; then
    echo "$FIRST_WATCHDOG_PID" > "$DIR/watchdog.pid"
  fi
  echo "[start] Watchdog already running (PID $FIRST_WATCHDOG_PID)"
  exit 0
fi

# Detect an existing runner started directly/orphaned (or holding state/runner.lock)
# so we do not start a second watchdog that would immediately fail on the lock.
RUNNER_PIDS="$(
  {
    pgrep -f "${DIR}/runner\.py" 2>/dev/null || true
    pgrep -f '^\./runner\.sh$' 2>/dev/null || true
    pgrep -f "^${DIR}/runner\.sh$" 2>/dev/null || true
  } | sort -u | tr '\n' ' '
)"
RUNNER_PIDS="${RUNNER_PIDS# }"
RUNNER_PIDS="${RUNNER_PIDS% }"
if [[ -n "$RUNNER_PIDS" ]]; then
  echo "[start] runner.py already running (PID(s): ${RUNNER_PIDS}) without a watchdog; not starting another watchdog. Use ./status.sh or ./stop.sh."
  exit 0
fi
if runner_lock_held; then
  echo "[start] state/runner.lock is held by an existing runner; not starting another watchdog. Use ./status.sh or ./stop.sh."
  exit 0
fi

# Clear any prior graceful-stop sentinel before launching
rm -f "$DIR/state/stop.requested"

WATCHDOG_RETRY_BASE_SEC="${AO_WATCHDOG_RETRY_BASE_SEC:-30}"
WATCHDOG_RETRY_MAX_SEC="${AO_WATCHDOG_RETRY_MAX_SEC:-300}"
WATCHDOG_MAX_RETRIES="${AO_WATCHDOG_MAX_RETRIES:-5}"
WATCHDOG_HEALTHY_RUN_SEC="${AO_WATCHDOG_HEALTHY_RUN_SEC:-300}"

nohup env \
  AO_WATCHDOG_RETRY_BASE_SEC="$WATCHDOG_RETRY_BASE_SEC" \
  AO_WATCHDOG_RETRY_MAX_SEC="$WATCHDOG_RETRY_MAX_SEC" \
  AO_WATCHDOG_MAX_RETRIES="$WATCHDOG_MAX_RETRIES" \
  AO_WATCHDOG_HEALTHY_RUN_SEC="$WATCHDOG_HEALTHY_RUN_SEC" \
  bash -c '
  BASE_DIR="$1"
  shift
  retry_base="${AO_WATCHDOG_RETRY_BASE_SEC:-30}"
  retry_max="${AO_WATCHDOG_RETRY_MAX_SEC:-300}"
  max_retries="${AO_WATCHDOG_MAX_RETRIES:-5}"
  healthy_sec="${AO_WATCHDOG_HEALTHY_RUN_SEC:-300}"
  failures=0
  pid_file="$BASE_DIR/watchdog.pid"
  cleanup_pid_file() {
    local current=""
    [[ -f "$pid_file" ]] || return 0
    read -r current < "$pid_file" || true
    if [[ "$current" == "$$" ]]; then
      rm -f "$pid_file"
    fi
  }
  trap cleanup_pid_file EXIT
  trap "exit 143" TERM
  trap "exit 130" INT
  while true; do
    if [[ -f "$BASE_DIR/state/stop.requested" ]]; then
      echo "[watchdog] $(date -Iseconds) stop requested; exiting cleanly." >> "$BASE_DIR/logs/watchdog.log"
      rm -f "$BASE_DIR/state/stop.requested"
      break
    fi
    runner_py="$BASE_DIR/.venv/bin/python"
    [[ -x "$runner_py" ]] || runner_py="python3"
    echo "[watchdog] $(date -Iseconds) starting runner.py $*" >> "$BASE_DIR/logs/watchdog.log"
    start_ts="$(date +%s)"
    runner_rc=0
    AO_NO_STDOUT_LOG=1 "$runner_py" "$BASE_DIR/runner.py" "$@" >> "$BASE_DIR/logs/watchdog.log" 2>&1 || runner_rc=$?
    end_ts="$(date +%s)"
    if [[ "$runner_rc" -eq 10 ]]; then
      echo "[watchdog] $(date -Iseconds) runner hit max_tasks_per_run (exit 10); exiting watchdog cleanly." >> "$BASE_DIR/logs/watchdog.log"
      break
    fi
    if [[ -f "$BASE_DIR/state/stop.requested" ]]; then
      echo "[watchdog] $(date -Iseconds) runner stopped gracefully; exiting watchdog." >> "$BASE_DIR/logs/watchdog.log"
      rm -f "$BASE_DIR/state/stop.requested"
      break
    fi
    if [[ "$runner_rc" -eq 0 ]]; then
      echo "[watchdog] $(date -Iseconds) runner exited cleanly (exit 0); exiting watchdog cleanly." >> "$BASE_DIR/logs/watchdog.log"
      break
    fi
    if (( end_ts - start_ts >= healthy_sec )); then
      failures=0
    fi
    failures=$((failures + 1))
    if (( failures > max_retries )); then
      echo "[watchdog] $(date -Iseconds) runner exited with code $runner_rc; giving up after $failures failure(s) (max_retries=$max_retries)." >> "$BASE_DIR/logs/watchdog.log"
      exit 1
    fi
    delay=$(( retry_base * (2 ** (failures - 1)) ))
    if (( delay > retry_max )); then delay="$retry_max"; fi
    if (( delay < 0 )); then delay=0; fi
    echo "[watchdog] $(date -Iseconds) runner exited with code $runner_rc; restarting in ${delay}s (failure $failures/$max_retries)..." >> "$BASE_DIR/logs/watchdog.log"
    sleep "$delay" || break
  done
  ' _ "$DIR" "$@" >/dev/null 2>&1 &
echo $! > "$DIR/watchdog.pid"
WATCHDOG_PID_VALUE="$(cat "$DIR/watchdog.pid")"
if ! kill -0 "$WATCHDOG_PID_VALUE" 2>/dev/null || ! is_watchdog_pid "$WATCHDOG_PID_VALUE"; then
  rm -f "$DIR/watchdog.pid"
fi
echo "[start] Watchdog started (PID $WATCHDOG_PID_VALUE). Check status with: $DIR/status.sh"
