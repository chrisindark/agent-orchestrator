#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

usage() {
  cat <<'EOF'
Usage: ./status.sh [--help]

Takes no arguments. Prints, in order:
  1. Proxy health (GET /health on 127.0.0.1:$PROXY_PORT, default 47821).
  2. Process state for proxy/watchdog PID files (RUNNING/STOPPED).
  3. Per-project state from state/state.json (last status, active task,
     completed/blocked counts) and daily model-call usage.
  4. Repo hygiene audit (preview.py --hygiene: leftover ao stashes/branches).
  5. Last 15 lines of logs/runner.log.

See also: ./logs.sh --help (live log tailing), ./preview.sh --help (queues).
EOF
}

if [[ $# -gt 0 ]]; then
  case "$1" in
    -h|--help) usage; exit 0 ;;
    *) echo "[status] Unknown option: $1 (use --help)" >&2; usage >&2; exit 2 ;;
  esac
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

echo "=== PROXY HEALTH ==="
HEALTH="$(curl -sf "http://127.0.0.1:${PORT}/health" 2>/dev/null || true)"
if [[ -n "$HEALTH" ]]; then
  printf '%s' "$HEALTH" | "$PY" -m json.tool 2>/dev/null || printf '%s\n' "$HEALTH"
else
  echo "(proxy not running)"
fi

echo "=== PROCESSES ==="
for name in proxy watchdog; do
  if [[ -f "$DIR/$name.pid" ]] && kill -0 "$(cat "$DIR/$name.pid")" 2>/dev/null; then
    echo "$name: RUNNING (PID $(cat "$DIR/$name.pid"))"
  else
    echo "$name: STOPPED"
  fi
done

echo "=== PROJECT STATE ==="
if [[ -f "$DIR/state/state.json" ]]; then
  "$PY" - "$DIR/state/state.json" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    print(f"(failed to parse state.json: {exc})")
    sys.exit(0)

projects = data.get("projects") if isinstance(data, dict) else None
if isinstance(projects, dict) and projects:
    print(f"{'PROJECT':<20} {'LAST_STATUS':<32} {'ACTIVE_TASK':<24} {'COMPLETED':>9} {'BLOCKED':>7}")
    for name in sorted(projects):
        pstate = projects.get(name) if isinstance(projects.get(name), dict) else {}
        last_status = str(pstate.get("last_status") or "-")
        active = pstate.get("active_task")
        if isinstance(active, dict):
            active_name = str(active.get("task_id") or active.get("title") or "-")
        elif active:
            active_name = str(active)
        else:
            active_name = "-"
        completed = pstate.get("completed")
        blocked = pstate.get("blocked")
        completed_count = len(completed) if isinstance(completed, list) else 0
        blocked_count = len(blocked) if isinstance(blocked, list) else 0
        print(
            f"{str(name)[:20]:<20} {last_status[:32]:<32} {active_name[:24]:<24} "
            f"{completed_count:>9} {blocked_count:>7}"
        )
else:
    print("(no project state)")

daily = data.get("daily_usage") if isinstance(data, dict) else None
if isinstance(daily, dict) and daily:
    print("DAILY USAGE:")
    for day in sorted(daily):
        entry = daily.get(day) if isinstance(daily.get(day), dict) else {}
        total = entry.get("total_calls", 0)
        free = entry.get("opencode_free_calls", 0)
        by_model = entry.get("by_model") if isinstance(entry.get("by_model"), dict) else {}
        models = ", ".join(f"{model}={count}" for model, count in sorted(by_model.items()))
        line = f"  {day}: total_calls={total} opencode_free_calls={free}"
        if models:
            line += f" by_model=[{models}]"
        print(line)
else:
    print("DAILY USAGE: (none)")
PY
else
  echo "(no state yet)"
fi

echo "=== REPO HYGIENE ==="
"$PY" "$DIR/preview.py" --hygiene || true

echo "=== RECENT RUNNER LOG ==="
tail -n 15 "$DIR/logs/runner.log" 2>/dev/null || echo "(no runner log yet)"
