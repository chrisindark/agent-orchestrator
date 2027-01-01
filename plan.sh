#!/usr/bin/env bash
# Plan tasks natively with the orchestrator itself and populate project queues.
#
# Runs ao-orchestrator (read-only) against each project's ROADMAP/milestones,
# AGENTS.md, recent commits, and completed/blocked history, then appends the
# suggested task(s) to queues/<project>.json as "pending". Never edits target
# repositories, never commits, and never pushes. Requires the proxy running
# (./start.sh). If the ./runner.sh loop is running, it picks up enqueued tasks
# automatically; stop it first (./stop.sh) if you want to review/edit the
# queue entries before execution.
#
# Usage:
#   ./plan.sh --project echo-gate              # plan 1 task and enqueue it
#   ./plan.sh --project echo-gate --count 3    # plan up to 3 tasks and enqueue them
#   ./plan.sh --project echo-gate --dry-run    # preview suggestions only; do not enqueue
#   ./plan.sh                                  # plan 1 task for each enabled project
#
# --enqueue is added by default unless --dry-run (or an explicit --enqueue) is given.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
PY="$DIR/.venv/bin/python"
[[ -x "$PY" ]] || PY="python3"

args=("$@")
enqueue=0
dry=0
for a in "$@"; do
  case "$a" in
    --enqueue) enqueue=1 ;;
    --dry-run) dry=1 ;;
  esac
done
if [[ "$enqueue" -eq 0 && "$dry" -eq 0 ]]; then
  args=(--enqueue "${args[@]}")
fi

exec "$PY" "$DIR/discover.py" "${args[@]}"
