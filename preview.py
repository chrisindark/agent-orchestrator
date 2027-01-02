#!/usr/bin/env python3
"""Preview queued FIFO tasks and next action per project before starting runner.py.

By default this makes ZERO LLM calls. Pass --discover to invoke ao-orchestrator
read-only for enabled clean repos whose FIFO queue is currently empty.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import subprocess
import sys
from typing import Any

BASE_DIR = pathlib.Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))

import runner  # noqa: E402

HYGIENE_DEFAULT_BRANCHES = {"main", "master", "staging", "production", "prod"}
HYGIENE_STASH_MARKERS = ("ao-interrupted-", "ao-blocked-")


def _git_lines(repo: pathlib.Path, args: list[str]) -> list[str]:
    """Run a read-only git command with a short timeout; empty list on any failure."""
    try:
        result = runner.run_cmd(["git", *args], repo, 10)
    except (OSError, subprocess.SubprocessError):
        return []
    if result.returncode != 0:
        return []
    return [line.rstrip("\n") for line in result.stdout.splitlines() if line.strip()]


def audit_repo_hygiene(proj: dict[str, Any]) -> dict[str, Any]:
    """Read-only audit of leftover orchestrator stashes and extra local branches.

    Never modifies git state. Missing paths and non-git directories return empty
    lists instead of raising.
    """
    repo = pathlib.Path(proj["path"])
    audit: dict[str, Any] = {
        "name": proj.get("name", repo.name),
        "path": str(repo),
        "exists": repo.exists(),
        "ao_stashes": [],
        "extra_branches": [],
    }
    if not audit["exists"]:
        return audit

    stash_lines = _git_lines(repo, ["stash", "list", "--format=%gd: %s"])
    audit["ao_stashes"] = [
        line for line in stash_lines if any(marker in line for marker in HYGIENE_STASH_MARKERS)
    ]

    configured_branch = proj.get("branch") or "staging"
    excluded = HYGIENE_DEFAULT_BRANCHES | {configured_branch}
    branches = _git_lines(repo, ["branch", "--format=%(refname:short)"])
    audit["extra_branches"] = [b for b in branches if b not in excluded]
    return audit


def fmt_hygiene_report(audit: dict[str, Any]) -> str:
    lines = [f"=== {audit['name']} ===", f"  path:           {audit['path']}"]
    if not audit["exists"]:
        lines.append("  status:         MISSING (path does not exist)")
        return "\n".join(lines)

    stashes = audit["ao_stashes"]
    branches = audit["extra_branches"]
    lines.append(f"  ao stashes:     {len(stashes)}")
    lines.extend(f"      {line}" for line in stashes)
    lines.append(f"  extra branches: {len(branches)}")
    lines.extend(f"      {branch}" for branch in branches)
    if stashes or branches:
        lines.append("  status:         NEEDS CLEANUP (inspect stashes/branches manually)")
    else:
        lines.append("  status:         clean")
    return "\n".join(lines)


def has_unmet_deps(task: dict[str, Any], done_ids: set[str]) -> bool:
    return any(dep not in done_ids for dep in task.get("depends_on") or [])


def fmt_task(
    task: dict[str, Any],
    idx: int,
    done_ids: set[str] | None = None,
    is_next: bool | None = None,
) -> str:
    tid = task["task_id"]
    status = task.get("status", "pending")
    title = task.get("title", tid)
    branch = task.get("branch")
    br_tag = f" [branch:{branch}]" if branch else ""
    tier = task.get("tier")
    tier_tag = f" [tier:{tier}]" if tier else ""
    waiting_tag = ""
    waiting: list[str] = []
    if status == "pending":
        done = done_ids or set()
        waiting = [dep for dep in task.get("depends_on") or [] if dep not in done]
        if waiting:
            waiting_tag = f" (waiting on: {', '.join(waiting)})"
    next_eligible = idx == 0 if is_next is None else is_next
    marker = (
        "→ NEXT"
        if next_eligible and status == "pending" and not waiting
        else f"  #{idx + 1} "
    )
    return f"    {marker} [{status}]{br_tag}{tier_tag} {tid}: {title}{waiting_tag}"


def main() -> int:
    parser = argparse.ArgumentParser(description="Show task queues and next task per project.")
    parser.add_argument("--config", default=str(runner.CONFIG_PATH))
    parser.add_argument("--project", help="Inspect only one project")
    parser.add_argument("--all", action="store_true", help="Include disabled projects")
    parser.add_argument(
        "--discover",
        action="store_true",
        help="For enabled clean repos with an empty queue, ask ao-orchestrator (read-only) what it would pick",
    )
    parser.add_argument(
        "--hygiene",
        action="store_true",
        help="Read-only audit of leftover ao stashes and extra local task branches per repo",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="With --hygiene, print the audit as JSON",
    )
    args = parser.parse_args()

    cfg = runner.load_json(pathlib.Path(args.config), {})

    projects = cfg.get("projects", [])
    if args.project:
        projects = [p for p in projects if p["name"] == args.project]
        if not projects:
            print(f"Project '{args.project}' not found in {args.config}", file=sys.stderr)
            return 2
    elif not args.all:
        projects = [p for p in projects if p.get("enabled", False)]

    if args.hygiene:
        audits = [audit_repo_hygiene(p) for p in projects]
        if args.json:
            print(json.dumps(audits, indent=2))
        else:
            for audit in audits:
                print(fmt_hygiene_report(audit))
                print()
        return 0

    state = runner.load_json(
        runner.STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False}
    )

    if args.discover:
        proxy_url = cfg.get("proxy_url", "http://127.0.0.1:47821")
        if not runner.check_proxy_health(proxy_url):
            print(f"ERROR: --discover needs the proxy running at {proxy_url}/health", file=sys.stderr)
            return 1

    print(f"Idle notified: {state.get('idle_notified', False)}")
    print(f"Primary model: {cfg.get('primary_model')}")
    print()

    for proj in projects:
        name = proj["name"]
        repo = pathlib.Path(proj["path"])
        expected_branch = proj.get("branch", "staging")
        enabled = proj.get("enabled", False)
        pstate = state.get("projects", {}).get(name, {})
        completed_ids = {t.get("task_id") for t in pstate.get("completed", [])}
        blocked_ids = {t.get("task_id") for t in pstate.get("blocked", [])}

        qpath = runner.resolve_queue_path(proj, cfg)
        queue = runner.load_queue(qpath)
        normalized_queue = [runner.normalize_task(t, proj) for t in queue]
        done_ids = completed_ids | {
            nt["task_id"] for nt in normalized_queue if nt.get("status") == "done"
        }
        pending_entries = [
            nt for nt in normalized_queue if nt.get("status", "pending") == "pending"
        ]
        pending = [
            nt for nt in pending_entries
            if nt["task_id"] not in completed_ids and nt["task_id"] not in blocked_ids
        ]
        other_items = [
            nt for nt in normalized_queue if nt.get("status", "pending") != "pending"
        ]

        print(f"=== {name} ({'enabled' if enabled else 'disabled'}) ===")
        print(f"  path:      {repo}")
        print(f"  queue:     {qpath} ({len(pending)} pending / {len(queue)} total)")
        print(
            f"  state:     {pstate.get('last_status', 'idle')} | "
            f"completed={len(completed_ids)} | blocked={len(blocked_ids)}"
        )
        reconcile_report = runner.reconcile_project(proj, cfg, state)
        conflict_lines = runner.reconcile_finding_lines(reconcile_report)
        if conflict_lines:
            print(
                f"  conflicts: {len(conflict_lines)} queue/state conflict(s) "
                "(inspect/fix with runner.py --reconcile)"
            )
            for line in conflict_lines:
                print(f"      {line}")

        if not repo.exists():
            print("  next:      SKIP (path missing)")
            print()
            continue

        branch = runner.git_branch(repo)
        dirty = runner.git_is_dirty(repo)
        head = runner.git_head(repo)
        print(
            f"  git:       branch={branch or '?'} (expect {expected_branch}) | "
            f"dirty={dirty} | HEAD={head[:8] if head else '?'}"
        )

        if pending:
            next_pos = next(
                (
                    i
                    for i, nt in enumerate(pending)
                    if not has_unmet_deps(nt, done_ids)
                ),
                None,
            )
            print("  pending queue (FIFO order):")
            for i, nt in enumerate(pending):
                print(fmt_task(nt, i, done_ids, is_next=(i == next_pos)))
            if next_pos is None:
                if not enabled:
                    print("  next:      DISABLED (all pending tasks are waiting on dependencies)")
                elif branch != expected_branch:
                    print(f"  next:      SKIP (wrong branch '{branch}')")
                elif dirty:
                    print("  next:      SKIP (dirty worktree — commit/stash WIP first)")
                else:
                    print("  next:      WAITING (all pending tasks are waiting on dependencies)")
            else:
                next_tid = pending[next_pos]["task_id"]
                if not enabled:
                    print(f"  next:      DISABLED (would pop '{next_tid}' when enabled)")
                elif branch != expected_branch:
                    print(f"  next:      SKIP (wrong branch '{branch}')")
                elif dirty:
                    print("  next:      SKIP (dirty worktree — commit/stash WIP first)")
                else:
                    print(f"  next:      POP FIFO task '{next_tid}' (no orchestrator LLM call)")
        else:
            queue_only = runner.is_queue_only(proj, cfg)
            idle_skip, idle_reason = runner.should_skip_idle_orchestrator(repo, pstate, cfg)
            if not enabled:
                print("  next:      DISABLED")
            elif branch != expected_branch:
                print(f"  next:      SKIP (wrong branch '{branch}')")
            elif dirty:
                print("  next:      SKIP (dirty worktree — commit/stash WIP first)")
            elif args.discover:
                print("  next:      Querying ao-orchestrator (read-only)...")
                ok, plan = runner.ask_orchestrator(repo, proj, cfg, state, pstate)
                if not ok:
                    print("             (ao-orchestrator invocation failed)")
                elif not plan:
                    print("             (no valid JSON returned)")
                elif plan.get("action") == "NONE":
                    print(f"             NONE ({plan.get('reason', '')})")
                else:
                    print(f"             → SUGGESTED: {plan.get('task_id')}: {plan.get('title')}")
                    if plan.get("rationale"):
                        print(f"               rationale: {plan.get('rationale')}")
            elif queue_only:
                print(f"  next:      IDLE (queue-only mode; run discover.py --project {name} to find tasks)")
            elif idle_skip:
                print(f"  next:      IDLE (skipping ao-orchestrator: {idle_reason})")
            else:
                print("  next:      Queue empty → fallback to ao-orchestrator on roadmap (pass --discover to preview)")

        if other_items:
            print("  non-pending queue entries:")
            for nt in other_items[-5:]:
                print(f"      [{nt.get('status', '?')}] {nt['task_id']}: {nt['title']}")
        print()

    return 0


if __name__ == "__main__":
    sys.exit(main())
