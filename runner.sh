#!/usr/bin/env bash
# Run the task execution loop with explicit flags (e.g. --dry-run, --once, --stats).
# Thin bash wrapper around runner.py; all arguments pass through.
# For the long-running background loop, prefer ./start.sh.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

exec "$PY" "$DIR/runner.py" "$@"
