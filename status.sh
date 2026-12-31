#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"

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
  printf '%s' "$HEALTH" | python3 -m json.tool 2>/dev/null || printf '%s\n' "$HEALTH"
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
  python3 - "$DIR/state/state.json" <<'PY'
import json
import sys

try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        data = json.load(fh)
except Exception as exc:
    print(f"(failed to parse state.json: {exc})")
    sys.exit(0)
print("\n".join(json.dumps(data, indent=2).splitlines()[:60]))
PY
else
  echo "(no state yet)"
fi

echo "=== REPO HYGIENE ==="
python3 "$DIR/preview.py" --hygiene || true

echo "=== RECENT RUNNER LOG ==="
tail -n 15 "$DIR/logs/runner.log" 2>/dev/null || echo "(no runner log yet)"
