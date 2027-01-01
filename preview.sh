#!/usr/bin/env bash
# Inspect queues, git state, and next actions for each project (0 LLM calls by default).
# Thin bash wrapper around preview.py; all arguments pass through.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

for a in "$@"; do
  case "$a" in
    -h|--help)
      cat <<'EOF'
Usage: ./preview.sh [preview.py flags...]

Shows each project's queue (pending FIFO tasks, incl. [tier:...] tags),
git branch/dirty state, and next action. Read-only; 0 LLM calls unless
--discover is passed.

Common flags:
  (none)              Enabled projects only.
  --all               Include disabled projects.
  --project NAME      Inspect one project.
  --hygiene           Audit leftover ao stashes / extra local branches
                      (add --all and/or --json as needed).
  --discover          Read-only ao-orchestrator preview on empty queues
                      (requires the proxy from ./start.sh).
  --config PATH       Alternate projects.json path.

Full flag list from preview.py:
EOF
      exec "$PY" "$DIR/preview.py" --help
      ;;
  esac
done

exec "$PY" "$DIR/preview.py" "$@"
