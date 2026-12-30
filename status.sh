#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"

echo "=== PROXY HEALTH ==="
curl -sf http://127.0.0.1:${PROXY_PORT:-47821}/health | python3 -m json.tool 2>/dev/null || echo "(proxy not running)"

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
  python3 -m json.tool "$DIR/state/state.json" | head -n 60
else
  echo "(no state yet)"
fi

echo "=== RECENT RUNNER LOG ==="
tail -n 15 "$DIR/logs/runner.log" 2>/dev/null || echo "(no runner log yet)"
