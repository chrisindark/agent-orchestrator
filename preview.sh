#!/usr/bin/env bash
# Inspect queues, git state, and next actions for each project (0 LLM calls by default).
# Thin bash wrapper around preview.py; all arguments pass through.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

exec "$PY" "$DIR/preview.py" "$@"
