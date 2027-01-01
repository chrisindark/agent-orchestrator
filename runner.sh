#!/usr/bin/env bash
# Run the task execution loop with explicit flags (e.g. --dry-run, --once, --stats).
# Thin bash wrapper around runner.py; all arguments pass through.
# For the long-running background loop, prefer ./start.sh.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

for a in "$@"; do
  case "$a" in
    -h|--help)
      cat <<'EOF'
Usage: ./runner.sh [runner.py flags...]

Runs the task execution loop in the foreground. For the long-running
background loop (proxy + watchdog), use ./start.sh instead.

Common flags:
  --dry-run                 Validate repos/branches/queues; no LLM calls,
                            no mutations.
  --project NAME            Only run one project.
  --once                    Single pass over projects, then exit.
  --no-push                 Execute tasks but never commit/push.
  --max-tasks N             Stop cleanly after N done/blocked tasks (exit 10).
  --max-parallel-repos N    Repo workers: 1 = sequential, N = up to N repos,
                            0 = all enabled.
  --requeue TASK_ID         Reset a blocked/in_progress task to pending
                            (requires --project; no proxy/LLM needed).
  --stats [--json]          Summarize state/history.jsonl and exit.
  --prune-logs              Delete expired step logs/patches and exit.
  --allow-dirty             Allow dirty worktrees (not recommended).

Full flag list from runner.py:
EOF
      exec "$PY" "$DIR/runner.py" --help
      ;;
  esac
done

exec "$PY" "$DIR/runner.py" "$@"
