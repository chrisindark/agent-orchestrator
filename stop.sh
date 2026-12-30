#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
STOP_PROXY="${1:-}"

if [[ -f "$DIR/watchdog.pid" ]]; then
  PID="$(cat "$DIR/watchdog.pid")"
  if kill -0 "$PID" 2>/dev/null; then
    pkill -TERM -P "$PID" 2>/dev/null || true
    kill -TERM "$PID" 2>/dev/null || true
    echo "[stop] Stopped watchdog (PID $PID)"
  fi
  rm -f "$DIR/watchdog.pid"
fi

if [[ "$STOP_PROXY" == "--all" && -f "$DIR/proxy.pid" ]]; then
  PPID_VAL="$(cat "$DIR/proxy.pid")"
  if kill -0 "$PPID_VAL" 2>/dev/null; then
    kill -TERM "$PPID_VAL" 2>/dev/null || true
    echo "[stop] Stopped proxy (PID $PPID_VAL)"
  fi
  rm -f "$DIR/proxy.pid"
else
  echo "[stop] Proxy left running (use './stop.sh --all' to stop it too)."
fi
