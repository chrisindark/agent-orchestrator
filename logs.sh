#!/usr/bin/env bash
# View live orchestrator logs without tailing runner/proxy/watchdog separately.
#
# Usage:
#   ./logs.sh                          # last 50 lines of all three logs, then follow
#   ./logs.sh runner                   # only runner.log
#   ./logs.sh proxy --lines 100        # only proxy.log, last 100 lines, then follow
#   ./logs.sh watchdog --no-follow     # snapshot only, no following
#   ./logs.sh --lines 20 --no-follow   # last 20 lines of all three, exits
#
# With multiple logs, tail prints a "==> logs/<name>.log <==" header before each
# file's chunk so the interleaved stream stays attributable. Ctrl-C stops.
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"
LINES=50
FOLLOW=1
LOG=""

usage() {
  cat <<'EOF'
Usage: ./logs.sh [runner|proxy|watchdog] [--lines N] [--no-follow] [-h|--help]

Tails the orchestrator's core logs in one place (no separate tail -f per log).
With no log name, all three are shown interleaved with
"==> logs/<name>.log <==" headers before each file's chunk.

Arguments:
  runner|proxy|watchdog   Show only that one log (logs/<name>.log).
                          Default: all three (runner, proxy, watchdog).
  --lines N               Lines of backlog to print before following
                          (default: 50). Must be a non-negative integer.
  --no-follow             Print the backlog snapshot and exit (no live tail).
  -h, --help              Show this help and exit.

Examples:
  ./logs.sh                          Last 50 lines of all three, then follow live.
  ./logs.sh runner                   Only runner.log, then follow.
  ./logs.sh proxy --lines 100        Only proxy.log, last 100 lines, then follow.
  ./logs.sh watchdog --no-follow     Snapshot of watchdog.log only; exits.
  ./logs.sh --lines 20 --no-follow   Last 20 lines of all three; exits.

Notes: missing log files are created empty under logs/. Ctrl-C stops following.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    runner|proxy|watchdog)
      if [[ -n "$LOG" ]]; then
        echo "ERROR: only one log name may be given" >&2
        usage >&2
        exit 2
      fi
      LOG="$1"
      shift
      ;;
    --lines)
      [[ $# -ge 2 ]] || { echo "ERROR: --lines requires a number" >&2; usage >&2; exit 2; }
      LINES="$2"
      shift 2
      ;;
    --no-follow)
      FOLLOW=0
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument '$1'" >&2
      usage >&2
      exit 2
      ;;
  esac
done

case "$LINES" in
  *[!0-9]*|'')
    echo "ERROR: --lines must be a non-negative integer (got '$LINES')" >&2
    exit 2
    ;;
esac

mkdir -p "$DIR/logs"
if [[ -n "$LOG" ]]; then
  files=("$DIR/logs/$LOG.log")
else
  files=("$DIR/logs/runner.log" "$DIR/logs/proxy.log" "$DIR/logs/watchdog.log")
fi
for f in "${files[@]}"; do
  [[ -f "$f" ]] || : > "$f"
done

if [[ "$FOLLOW" -eq 1 ]]; then
  exec tail -n "$LINES" -f "${files[@]}"
else
  exec tail -n "$LINES" "${files[@]}"
fi
