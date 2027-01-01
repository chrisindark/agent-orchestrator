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
  echo "Usage: ./logs.sh [runner|proxy|watchdog] [--lines N] [--no-follow]"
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
