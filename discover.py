#!/usr/bin/env python3
"""Manual, on-demand task discovery using ao-orchestrator (read-only on repos).

Keeps roadmap/codebase discovery decoupled from runner.py's queue-only execution loop:
- By default, prints suggested task(s) without modifying any queue or repository
  (./plan.sh wraps this script and adds --enqueue by default).
- Pass --enqueue to append discovered task(s) to queues/<project>.json as status="pending"
  so you can review/edit them before runner.py executes them. --dry-run makes the
  no-enqueue preview explicit (and conflicts with --enqueue).
- Never edits target repositories, never commits, and never pushes to staging.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import pathlib
import sys
from typing import Any

BASE_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import runner  # noqa: E402


def build_dedup_state(
    pstate: dict[str, Any],
    existing_queue_ids: set[str],
    seen_this_run: set[str],
) -> dict[str, Any]:
    """Build a read-only copy of pstate including queued/seen IDs so discovery won't repeat them."""
    existing_completed = list(pstate.get("completed", []))
    known_completed = {str(t.get("task_id", "")) for t in existing_completed}
    for tid in sorted(existing_queue_ids | seen_this_run):
        if tid and tid not in known_completed:
            existing_completed.append({"task_id": tid})
    return {
        "completed": existing_completed,
        "blocked": list(pstate.get("blocked", [])),
    }


def format_queue_entry(plan: dict[str, Any], proj: dict[str, Any]) -> dict[str, Any]:
    entry = runner.normalize_task(plan, proj)
    entry["status"] = "pending"
    entry["source"] = "discovery"
    entry["discovered_at"] = runner.now_iso()
    if plan.get("rationale"):
        entry["rationale"] = str(plan["rationale"]).strip()
    return entry


def print_task_human(entry: dict[str, Any], idx: int) -> None:
    print(f"  [{idx}] {entry['task_id']}: {entry['title']}")
    if entry.get("rationale"):
        print(f"      rationale:    {entry['rationale']}")
    if entry.get("files_to_check"):
        print(f"      files:        {', '.join(entry['files_to_check'])}")
    if entry.get("instructions"):
        first_line = entry["instructions"].strip().splitlines()[0]
        print(f"      instructions: {first_line}")
    if entry.get("acceptance_criteria"):
        print("      acceptance:")
        for crit in entry["acceptance_criteria"]:
            print(f"        - {crit}")
    if entry.get("test_cmd"):
        print(f"      test_cmd:     {entry['test_cmd']}")


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Discover candidate tasks on demand via ao-orchestrator (never pushes code)."
    )
    parser.add_argument("--config", default=str(runner.CONFIG_PATH))
    parser.add_argument("--project", help="Discover tasks for one project (works for disabled repos too)")
    parser.add_argument("--all", action="store_true", help="Include disabled projects when --project is omitted")
    parser.add_argument(
        "--count",
        type=int,
        default=1,
        help="Maximum number of distinct tasks to discover per project (default: 1)",
    )
    parser.add_argument(
        "--enqueue",
        action="store_true",
        help="Append discovered task(s) to queues/<project>.json as pending (still never edits or pushes repo)",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Preview suggested task(s) only; never enqueue (conflicts with --enqueue)",
    )
    parser.add_argument("--json", action="store_true", help="Emit JSON output to stdout")
    args = parser.parse_args()

    if args.count < 1:
        print("ERROR: --count must be >= 1", file=sys.stderr)
        return 2
    if args.enqueue and args.dry_run:
        print("ERROR: --enqueue and --dry-run cannot be used together", file=sys.stderr)
        return 2

    cfg = runner.load_json(pathlib.Path(args.config), {})
    state = runner.load_json(
        runner.STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False}
    )

    projects = cfg.get("projects", [])
    if args.project:
        projects = [p for p in projects if p["name"] == args.project]
        if not projects:
            print(f"ERROR: project '{args.project}' not found in {args.config}", file=sys.stderr)
            return 2
    elif not args.all:
        projects = [p for p in projects if p.get("enabled", False)]

    if not projects:
        print("No matching projects found.", file=sys.stderr)
        return 0

    proxy_url = cfg.get("proxy_url", "http://127.0.0.1:47821")
    if not runner.check_proxy_health(proxy_url):
        print(
            f"ERROR: TokenRouter queue proxy is not reachable at {proxy_url}/health. Start it with ./start.sh",
            file=sys.stderr,
        )
        return 1

    # When emitting JSON, keep stdout strictly JSON by directing runner logs to stderr?
    # Note: runner.log() prints to stdout, so avoid noisy runner logs inside --json mode by checking later.
    results: dict[str, Any] = {}
    out = sys.stderr if args.json else sys.stdout

    for proj in projects:
        name = proj["name"]
        repo = pathlib.Path(proj["path"])
        expected_branch = proj.get("branch", "staging")
        pstate = state.get("projects", {}).get(name, {"completed": [], "blocked": []})
        qpath = runner.resolve_queue_path(proj, cfg)
        raw_queue = runner.load_queue(qpath)

        existing_queue_ids = {
            runner.normalize_task(item, proj)["task_id"] for item in raw_queue
        }
        completed_ids = {str(t.get("task_id", "")) for t in pstate.get("completed", [])}
        blocked_ids = {str(t.get("task_id", "")) for t in pstate.get("blocked", [])}
        known_ids = existing_queue_ids | completed_ids | blocked_ids

        print(f"=== {name} ===", file=out)
        print(f"  repo:  {repo}", file=out)
        print(f"  queue: {qpath} ({len(raw_queue)} existing item(s))", file=out)

        if not repo.exists():
            print("  skip:  path missing", file=out)
            results[name] = {"status": "missing_path", "discovered": [], "enqueued": 0}
            continue

        branch = runner.git_branch(repo)
        dirty = runner.git_is_dirty(repo)
        if branch != expected_branch:
            print(f"  warn:  branch is '{branch}', expected '{expected_branch}' (continuing read-only)", file=out)
        if dirty:
            print("  warn:  working tree is dirty (continuing read-only)", file=out)

        discovered: list[dict[str, Any]] = []
        seen_this_run: set[str] = set()
        stop_reason = ""

        for attempt in range(1, args.count + 1):
            print(f"  querying ao-orchestrator ({attempt}/{args.count})...", file=out)
            dedup_state = build_dedup_state(pstate, existing_queue_ids, seen_this_run)
            with contextlib.redirect_stdout(out):
                ok, plan = runner.ask_orchestrator(repo, proj, cfg, state, dedup_state)
            if not ok:
                stop_reason = "orchestrator_failed"
                print("  error: ao-orchestrator invocation failed", file=out)
                break
            if not plan:
                stop_reason = "invalid_json"
                print("  error: ao-orchestrator did not return valid JSON", file=out)
                break
            if plan.get("action") == "NONE":
                stop_reason = f"NONE: {plan.get('reason', '')}".strip()
                print(f"  result: NONE ({plan.get('reason', '')})", file=out)
                break

            entry = format_queue_entry(plan, proj)
            tid = entry["task_id"]
            if tid in known_ids or tid in seen_this_run:
                stop_reason = f"duplicate:{tid}"
                print(f"  skip:  orchestrator returned already-known task_id '{tid}'", file=out)
                break

            seen_this_run.add(tid)
            discovered.append(entry)
            if not args.json:
                print_task_human(entry, len(discovered))

        enqueued = 0
        if args.enqueue and discovered:
            # Re-read the queue under the cross-process lock so concurrent
            # runner/cleanup updates are never overwritten, and preserve the
            # optional {"tasks": [...]} wrapper plus unknown fields.
            with runner.queue_lock(qpath):
                current_queue, wrapper = runner.load_queue_document(qpath)
                present_ids = {
                    runner.normalize_task(item, proj)["task_id"] for item in current_queue
                }
                for entry in discovered:
                    tid = entry["task_id"]
                    if tid in present_ids:
                        continue
                    current_queue.append(entry)
                    present_ids.add(tid)
                    enqueued += 1
                if enqueued:
                    runner.save_queue(qpath, current_queue, wrapper)
            if enqueued:
                print(f"  enqueued {enqueued} task(s) into {qpath}", file=out)
            else:
                print(f"  skip:  discovered task(s) already present in {qpath.name}", file=out)
        elif discovered and not args.json:
            if args.dry_run:
                print(f"\n  (dry-run only — nothing enqueued in {qpath.name})", file=out)
            else:
                print(f"\n  (dry discovery only — re-run with --enqueue to add to {qpath.name})", file=out)

        results[name] = {
            "status": stop_reason or "ok",
            "queue_path": str(qpath),
            "discovered": discovered,
            "enqueued": enqueued,
        }
        print(file=out)

    if args.json:
        print(json.dumps(results, indent=2))

    return 0


if __name__ == "__main__":
    sys.exit(main())
