#!/usr/bin/env python3
"""Preview queued FIFO tasks and next action per project before starting runner.py.

By default this makes ZERO LLM calls. Pass --discover to invoke ao-orchestrator
read-only for enabled clean repos whose FIFO queue is currently empty.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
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


def collect_project_conflicts(
    proj: dict[str, Any], cfg: dict[str, Any], state: dict[str, Any]
) -> tuple[dict[str, Any], list[str]]:
    """Return the reconcile report and display lines shared by preview/status."""
    report = runner.reconcile_project(proj, cfg, state)
    return report, runner.reconcile_finding_lines(report)


def _as_int(value: Any, default: int = 0) -> int:
    if value is None:
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _as_float(value: Any, default: float = 0.0) -> float:
    if value is None:
        return default
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _d(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _l(value: Any) -> list[Any]:
    return value if isinstance(value, list) else []


def parse_pid_list(value: Any) -> list[str]:
    """Parse PIDs from a whitespace/comma string or sequence, preserving order."""
    if value is None:
        return []
    if isinstance(value, (list, tuple, set)):
        raw: list[str] = []
        for item in value:
            raw.extend(str(item).replace(",", " ").split())
    else:
        raw = str(value).replace(",", " ").split()
    pids: list[str] = []
    for part in raw:
        pid = part.strip()
        if pid and pid not in pids:
            pids.append(pid)
    return pids


def summarize_processes(
    watchdog_pids: Any = None,
    proxy_pids: Any = None,
    runner_pids: Any = None,
) -> dict[str, Any]:
    processes: dict[str, Any] = {}
    for name, raw in (
        ("watchdog", watchdog_pids),
        ("proxy", proxy_pids),
        ("runner", runner_pids),
    ):
        pids = parse_pid_list(raw)
        processes[name] = {"running": bool(pids), "pids": pids}
    return processes


def _normalize_processes(processes: Any) -> dict[str, Any]:
    if isinstance(processes, dict):
        normalized: dict[str, Any] = {}
        for name in ("watchdog", "proxy", "runner"):
            entry = processes.get(name)
            if isinstance(entry, dict):
                pids = parse_pid_list(entry.get("pids"))
                normalized[name] = {
                    "running": bool(entry.get("running", bool(pids))) and bool(pids),
                    "pids": pids,
                }
            else:
                pids = parse_pid_list(entry)
                normalized[name] = {"running": bool(pids), "pids": pids}
        return normalized
    return summarize_processes()


def summarize_proxy_health(health: dict[str, Any] | None) -> dict[str, Any]:
    """Build the concise proxy summary (requests/success/429/retry/key cooldowns)."""
    summary: dict[str, Any] = {
        "running": False,
        "ok": False,
        "uptime_sec": None,
        "total_requests": 0,
        "total_success": 0,
        "total_429": 0,
        "total_retries": 0,
        "consecutive_retries": 0,
        "total_retry_sleep_sec": 0.0,
        "last_retry_wait_sec": 0.0,
        "in_flight": 0,
        "queued": 0,
        "tokens_total": 0,
        "providers": {},
        "key_cooldowns": [],
        "cooling_keys": 0,
    }
    if not isinstance(health, dict) or not health:
        return summary

    provider_429_total = 0
    providers: dict[str, Any] = {}
    key_cooldowns: list[dict[str, Any]] = []
    for name in sorted(str(k) for k in _d(health.get("providers"))):
        pdata = _d(_d(health.get("providers")).get(name))
        keys: list[dict[str, Any]] = []
        cooling_keys: list[dict[str, Any]] = []
        max_key_cooldown = 0.0
        for raw_key in _l(pdata.get("keys")):
            if not isinstance(raw_key, dict):
                continue
            remaining = _as_float(raw_key.get("cooldown_remaining_sec"))
            key_entry = {
                "key": str(raw_key.get("key") or "?"),
                "cooldown_remaining_sec": round(max(0.0, remaining), 1),
                "in_flight": bool(raw_key.get("in_flight")),
                "total_requests": _as_int(raw_key.get("total_requests")),
                "total_success": _as_int(raw_key.get("total_success")),
                "total_429": _as_int(raw_key.get("total_429")),
            }
            keys.append(key_entry)
            if remaining > 0:
                cooling_entry = {"provider": name, **key_entry}
                cooling_keys.append(cooling_entry)
                key_cooldowns.append(cooling_entry)
                max_key_cooldown = max(max_key_cooldown, remaining)
        key_count = len(keys) if pdata.get("key_count") is None else _as_int(pdata.get("key_count"))
        model_cooldowns = {
            str(model): round(_as_float(remaining), 1)
            for model, remaining in sorted(_d(pdata.get("model_cooldowns")).items())
            if _as_float(remaining) > 0
        }
        total_429 = _as_int(pdata.get("total_429"))
        provider_429_total += total_429
        providers[name] = {
            "configured": bool(pdata.get("configured", key_count > 0)),
            "key_count": key_count,
            "cooling_keys": len(cooling_keys),
            "max_key_cooldown_sec": round(max_key_cooldown, 1),
            "keys": keys,
            "total_requests": _as_int(pdata.get("total_requests")),
            "total_success": _as_int(pdata.get("total_success")),
            "total_429": total_429,
            "cooldown_remaining_sec": round(_as_float(pdata.get("cooldown_remaining_sec")), 1),
            "model_cooldowns": model_cooldowns,
            "current_interval_sec": _as_float(pdata.get("current_interval_sec")),
            "min_interval_sec": _as_float(pdata.get("min_interval_sec")),
            "consecutive_successes": _as_int(pdata.get("consecutive_successes")),
        }

    total_429 = (
        _as_int(health.get("total_429"))
        if "total_429" in health
        else provider_429_total
    )
    uptime = health.get("uptime_sec")
    summary.update(
        {
            "running": True,
            "ok": bool(health.get("ok", True)),
            "uptime_sec": round(_as_float(uptime), 1) if uptime is not None else None,
            "total_requests": _as_int(health.get("total_requests")),
            "total_success": _as_int(health.get("total_success")),
            "total_429": total_429,
            "total_retries": _as_int(health.get("total_retries")),
            "consecutive_retries": _as_int(health.get("consecutive_retries")),
            "total_retry_sleep_sec": round(_as_float(health.get("total_retry_sleep_sec")), 1),
            "last_retry_wait_sec": round(_as_float(health.get("last_retry_wait_sec")), 1),
            "in_flight": _as_int(health.get("in_flight")),
            "queued": _as_int(health.get("queued")),
            "tokens_total": _as_int(health.get("tokens_total")),
            "providers": providers,
            "key_cooldowns": key_cooldowns,
            "cooling_keys": len(key_cooldowns),
        }
    )
    return summary


def format_proxy_summary(summary: dict[str, Any]) -> list[str]:
    lines = ["=== PROXY HEALTH ==="]
    if not summary.get("running"):
        lines.append("(proxy not running)")
        return lines
    status = "UP" if summary.get("ok", True) else "DEGRADED"
    line = (
        f"status: {status} | requests={_as_int(summary.get('total_requests'))} "
        f"success={_as_int(summary.get('total_success'))} "
        f"429={_as_int(summary.get('total_429'))} "
        f"retries={_as_int(summary.get('total_retries'))} "
        f"retry_sleep={_as_float(summary.get('total_retry_sleep_sec')):.1f}s "
        f"in_flight={_as_int(summary.get('in_flight'))} "
        f"queued={_as_int(summary.get('queued'))}"
    )
    if summary.get("uptime_sec") is not None:
        line += f" uptime={_as_float(summary.get('uptime_sec')):.0f}s"
    lines.append(line)
    providers = _d(summary.get("providers"))
    if not providers:
        lines.append("providers: (none)")
    else:
        lines.append("providers:")
        for name in sorted(providers):
            pdata = _d(providers.get(name))
            model_text = ", ".join(
                f"{model}={_as_float(remaining):.1f}s"
                for model, remaining in sorted(_d(pdata.get("model_cooldowns")).items())
            ) or "none"
            lines.append(
                f"  {name}: requests={_as_int(pdata.get('total_requests'))} "
                f"success={_as_int(pdata.get('total_success'))} "
                f"429={_as_int(pdata.get('total_429'))} "
                f"cooldown={_as_float(pdata.get('cooldown_remaining_sec')):.1f}s "
                f"keys={_as_int(pdata.get('key_count'))} "
                f"cooling={_as_int(pdata.get('cooling_keys'))} "
                f"model_cooldowns=[{model_text}]"
            )
    key_cooldowns = _l(summary.get("key_cooldowns"))
    parts = [
        f"{entry.get('provider', '?')}:{entry.get('key', '?')}="
        f"{_as_float(entry.get('cooldown_remaining_sec')):.1f}s"
        for entry in key_cooldowns
        if isinstance(entry, dict)
    ]
    lines.append("key cooldowns: " + (", ".join(parts) if parts else "none"))
    return lines


def collect_queue_counts(proj: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Count raw queue statuses (pending tasks stay counted even if state-blocked)."""
    qpath = runner.resolve_queue_path(proj, cfg)
    counts = {"pending": 0, "in_progress": 0, "blocked": 0, "done": 0}
    other: dict[str, int] = {}
    error: str | None = None
    items: list[Any] = []
    try:
        items = runner.load_queue(qpath)
    except Exception as exc:
        error = f"cannot read queue {qpath}: {exc}"
    for raw in items:
        try:
            status = str(runner.normalize_task(raw, proj).get("status") or "pending")
        except Exception:
            if isinstance(raw, dict):
                status = str(raw.get("status") or "pending")
            else:
                status = "pending"
        status = status.strip().lower() or "pending"
        if status in counts:
            counts[status] += 1
        else:
            other[status] = other.get(status, 0) + 1
    return {
        "path": str(qpath),
        "exists": qpath.exists(),
        "total": len(items),
        "counts": counts,
        "other": other,
        "error": error,
    }


def inspect_worktree(proj: dict[str, Any]) -> dict[str, Any]:
    expected_branch = str(proj.get("branch") or "staging")
    raw_path = proj.get("path")
    info: dict[str, Any] = {
        "path": str(raw_path) if raw_path else "",
        "exists": False,
        "branch": None,
        "expected_branch": expected_branch,
        "dirty": None,
    }
    if not raw_path:
        return info
    repo = pathlib.Path(str(raw_path))
    info["exists"] = repo.exists()
    if not info["exists"]:
        return info
    try:
        info["branch"] = runner.git_branch(repo)
    except Exception:
        info["branch"] = ""
    try:
        info["dirty"] = runner.git_is_dirty(repo)
    except Exception:
        info["dirty"] = None
    return info


def collect_project_warnings(
    proj: dict[str, Any], worktree: dict[str, Any] | None = None
) -> list[str]:
    """Actionable warnings for enabled projects (notes/worktree mismatches)."""
    if not bool(proj.get("enabled", False)):
        return []
    warnings: list[str] = []
    notes = str(proj.get("notes") or "")
    if re.search(r"\bdisabled\b", notes, re.IGNORECASE):
        warnings.append(
            "notes say Disabled but enabled=true (update notes or set enabled=false)"
        )
    if isinstance(worktree, dict):
        if not worktree.get("exists"):
            path = worktree.get("path") or proj.get("path") or "?"
            warnings.append(f"repo path missing: {path}")
        else:
            branch = worktree.get("branch")
            expected = worktree.get("expected_branch")
            if branch != expected:
                warnings.append(
                    f"wrong branch '{branch or '?'}' (expected '{expected}')"
                )
            if worktree.get("dirty"):
                warnings.append("worktree is dirty (commit or stash WIP before running)")
    return warnings


def collect_project_worker(pstate: dict[str, Any], enabled: bool) -> dict[str, Any]:
    active = pstate.get("active_task")
    if isinstance(active, dict):
        task_id = active.get("task_id") or active.get("title")
        return {
            "status": "busy",
            "active_task": str(task_id) if task_id else None,
            "round": active.get("round"),
        }
    if active:
        return {"status": "busy", "active_task": str(active), "round": None}
    if not enabled:
        return {"status": "disabled", "active_task": None, "round": None}
    return {"status": "idle", "active_task": None, "round": None}


def collect_project_status(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    *,
    check_git: bool = True,
) -> dict[str, Any]:
    name = str(proj.get("name") or "?")
    enabled = bool(proj.get("enabled", False))
    projects_state = state.get("projects") if isinstance(state, dict) else None
    pstate = (
        projects_state.get(name)
        if isinstance(projects_state, dict) and isinstance(projects_state.get(name), dict)
        else {}
    )
    queue = collect_queue_counts(proj, cfg)
    reconcile_report, conflicts = collect_project_conflicts(proj, cfg, state)
    if check_git:
        worktree = inspect_worktree(proj)
    else:
        repo_path = str(proj.get("path") or "")
        worktree = {
            "path": repo_path,
            "exists": pathlib.Path(repo_path).exists() if repo_path else False,
            "branch": None,
            "expected_branch": str(proj.get("branch") or "staging"),
            "dirty": None,
        }
    warnings = collect_project_warnings(proj, worktree)
    completed = pstate.get("completed")
    blocked = pstate.get("blocked")
    state_info = {
        "last_status": str(pstate.get("last_status") or "idle"),
        "last_run": pstate.get("last_run"),
        "completed": len(completed) if isinstance(completed, list) else 0,
        "blocked": len(blocked) if isinstance(blocked, list) else 0,
        "active_task": pstate.get("active_task"),
    }
    return {
        "name": name,
        "enabled": enabled,
        "path": str(proj.get("path") or ""),
        "branch": str(proj.get("branch") or "staging"),
        "expected_branch": worktree.get("expected_branch"),
        "queue": queue,
        "state": state_info,
        "worker": collect_project_worker(pstate, enabled),
        "worktree": worktree,
        "conflicts": conflicts,
        "drift": bool(reconcile_report.get("drift")),
        "reconcile_error": reconcile_report.get("error"),
        "warnings": warnings,
    }


def collect_guard_status(
    cfg: dict[str, Any],
    state: dict[str, Any],
    projects: list[dict[str, Any]],
    *,
    base_dir: pathlib.Path | None = None,
) -> dict[str, Any]:
    root = base_dir if base_dir is not None else BASE_DIR
    paths: list[pathlib.Path] = [pathlib.Path(root)]
    for proj in projects:
        raw_path = proj.get("path")
        if raw_path:
            paths.append(pathlib.Path(str(raw_path)))
    try:
        ok, reason = runner.check_preflight_guards(cfg, state, paths)
    except Exception as exc:
        return {"ok": True, "active": False, "reason": "", "error": str(exc)}
    return {
        "ok": bool(ok),
        "active": not bool(ok),
        "reason": str(reason or ""),
        "error": None,
    }


def read_recent_log(logs_dir: pathlib.Path | str | None, lines: int = 15) -> list[str]:
    if not logs_dir or lines <= 0:
        return []
    log_path = pathlib.Path(logs_dir) / "runner.log"
    if not log_path.exists():
        return []
    try:
        content = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    return content[-lines:]


def collect_status_report(
    cfg: dict[str, Any],
    state: dict[str, Any],
    *,
    projects: list[dict[str, Any]] | None = None,
    processes: Any = None,
    proxy_health: dict[str, Any] | None = None,
    logs_dir: pathlib.Path | str | None = None,
    check_git: bool = True,
    check_guard: bool = True,
    base_dir: pathlib.Path | None = None,
    recent_log_lines: int = 15,
) -> dict[str, Any]:
    """Collect the full status report shared by brief and --json output."""
    if not isinstance(state, dict):
        state = {}
    project_list = (
        list(projects) if projects is not None
        else [p for p in cfg.get("projects", []) if isinstance(p, dict)]
    )
    report_projects = [
        collect_project_status(proj, cfg, state, check_git=check_git)
        for proj in project_list
    ]
    enabled_projects = [proj for proj in project_list if proj.get("enabled", False)]
    guard = (
        collect_guard_status(cfg, state, enabled_projects or project_list, base_dir=base_dir)
        if check_guard
        else {"ok": True, "active": False, "reason": "", "error": None}
    )
    hygiene = [audit_repo_hygiene(proj) for proj in (enabled_projects or project_list)]
    proxy_summary = summarize_proxy_health(proxy_health)
    drift_projects = [
        item["name"] for item in report_projects if item.get("conflicts") or item.get("drift")
    ]
    all_conflicts = [
        f"{item['name']}: {line}" for item in report_projects for line in item.get("conflicts", [])
    ]
    config_warnings = [
        f"{item['name']}: {warning}"
        for item in report_projects
        for warning in item.get("warnings", [])
    ]
    return {
        "proxy": {
            "summary": proxy_summary,
            "health": proxy_health if isinstance(proxy_health, dict) else None,
        },
        "processes": _normalize_processes(processes),
        "guard": guard,
        "workers": [
            {"project": item["name"], "enabled": item["enabled"], **item["worker"]}
            for item in report_projects
        ],
        "projects": report_projects,
        "reconcile": {
            "had_drift": bool(drift_projects),
            "drift_projects": drift_projects,
            "finding_count": len(all_conflicts),
            "conflicts": all_conflicts,
        },
        "warnings": config_warnings,
        "hygiene": hygiene,
        "daily_usage": _d(state.get("daily_usage")),
        "recent_runner_log": read_recent_log(logs_dir, recent_log_lines),
    }


def _format_worker_label(worker: dict[str, Any]) -> str:
    status = str(worker.get("status") or "idle")
    if status == "busy":
        label = str(worker.get("active_task") or "?")
        if worker.get("round") is not None:
            label += f" r{worker.get('round')}"
        return f"busy({label})"
    return status


def format_status_report(report: dict[str, Any]) -> str:
    """Render the concise human-readable status report."""
    lines: list[str] = []
    proxy = _d(report.get("proxy"))
    proxy_summary = _d(proxy.get("summary"))
    lines.extend(format_proxy_summary(proxy_summary or summarize_proxy_health(None)))

    processes = _d(report.get("processes"))
    lines.append("=== PROCESSES ===")
    for name in ("watchdog", "proxy", "runner"):
        entry = _d(processes.get(name))
        pids = _l(entry.get("pids"))
        if entry.get("running") and pids:
            lines.append(f"{name}: RUNNING (PID {pids[0]})")
        else:
            lines.append(f"{name}: STOPPED")

    lines.append("=== WORKERS & GUARDS ===")
    guard = _d(report.get("guard"))
    if guard.get("active"):
        lines.append(f"guard: ACTIVE ({guard.get('reason') or 'paused'})")
    else:
        lines.append("guard: clear")
    if guard.get("error"):
        lines.append(f"guard check error: {guard['error']}")
    workers = _l(report.get("workers"))
    parts = [
        f"{worker.get('project', '?')}={_format_worker_label(worker)}"
        for worker in workers
        if isinstance(worker, dict)
    ]
    lines.append("workers: " + (", ".join(parts) if parts else "(none)"))

    lines.append("=== PROJECTS ===")
    projects = _l(report.get("projects"))
    if not projects:
        lines.append("(no projects configured)")
    for item in projects:
        if not isinstance(item, dict):
            continue
        tag = "enabled" if item.get("enabled") else "disabled"
        lines.append(f"{item.get('name', '?')} [{tag}] path={item.get('path', '')}")
        queue, counts, other = (
            _d(item.get("queue")),
            _d(_d(item.get("queue")).get("counts")),
            _d(_d(item.get("queue")).get("other")),
        )
        other_text = " other=" + ",".join(
            f"{status}={_as_int(count)}" for status, count in sorted(other.items())
        ) if other else ""
        lines.append(
            f"  queue: pending={_as_int(counts.get('pending'))} "
            f"in_progress={_as_int(counts.get('in_progress'))} "
            f"blocked={_as_int(counts.get('blocked'))} "
            f"done={_as_int(counts.get('done'))} "
            f"total={_as_int(queue.get('total'))}{other_text}"
        )
        if queue.get("error"):
            lines.append(f"  queue error: {queue['error']}")
        state_info, worker = _d(item.get("state")), _d(item.get("worker"))
        lines.append(
            f"  state: last_status={state_info.get('last_status', 'idle')} "
            f"completed={_as_int(state_info.get('completed'))} "
            f"blocked={_as_int(state_info.get('blocked'))} "
            f"worker={_format_worker_label(worker)}"
        )
        worktree = _d(item.get("worktree"))
        if worktree.get("exists"):
            lines.append(
                f"  git: branch={worktree.get('branch') or '?'} "
                f"(expect {worktree.get('expected_branch')}) "
                f"dirty={worktree.get('dirty')}"
            )
        elif worktree.get("path"):
            lines.append(f"  git: path MISSING ({worktree.get('path')})")
        warnings = _l(item.get("warnings"))
        if warnings:
            lines.append(f"  warnings: {len(warnings)}")
            lines.extend(f"    - {warning}" for warning in warnings)
        conflicts = _l(item.get("conflicts"))
        if conflicts:
            lines.append(
                f"  conflicts: {len(conflicts)} queue/state conflict(s) "
                "(inspect/fix with runner.py --reconcile)"
            )
            lines.extend(f"    - {conflict}" for conflict in conflicts)

    daily = _d(report.get("daily_usage"))
    lines.append("=== DAILY USAGE ===")
    if not daily:
        lines.append("  (none)")
    for day in sorted(daily):
        entry = _d(daily.get(day))
        by_model = _d(entry.get("by_model"))
        models = ", ".join(f"{model}={count}" for model, count in sorted(by_model.items()))
        line = (
            f"  {day}: total_calls={entry.get('total_calls', 0)} "
            f"opencode_free_calls={entry.get('opencode_free_calls', 0)}"
        )
        lines.append(line + (f" by_model=[{models}]" if models else ""))

    lines.append("=== REPO HYGIENE ===")
    hygiene = _l(report.get("hygiene"))
    if not hygiene:
        lines.append("(no enabled projects)")
    lines.extend(fmt_hygiene_report(audit) for audit in hygiene if isinstance(audit, dict))

    lines.append("=== QUEUE/STATE RECONCILE ===")
    reconcile = _d(report.get("reconcile"))
    if reconcile.get("had_drift"):
        drift_projects = reconcile.get("drift_projects") or []
        lines.append(
            f"status: DRIFT in {len(drift_projects)} project(s) "
            f"({_as_int(reconcile.get('finding_count'))} finding(s)): "
            + ", ".join(str(name) for name in drift_projects)
        )
        lines.append(
            "Dry-run only: no files were modified. Re-run with "
            "'./runner.sh --reconcile --apply' to repair after stopping the runner."
        )
    else:
        lines.append("status: clean (queue and state agree)")

    lines.append("=== RECENT RUNNER LOG ===")
    recent_log = _l(report.get("recent_runner_log"))
    if recent_log:
        lines.extend(str(line) for line in recent_log)
    else:
        lines.append("(no runner log yet)")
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
        "--status",
        action="store_true",
        help="Print a concise status report (queue counts, conflicts, warnings, guard, proxy)",
    )
    parser.add_argument("--brief", action="store_true", help="With --status, print the concise human-readable report (default)")
    parser.add_argument("--state", help="Path to state.json (default state/state.json)")
    parser.add_argument("--logs-dir", help="Path to logs directory used by --status for the recent runner log")
    parser.add_argument("--proxy-url", help="Proxy base URL used by --status for the /health summary")
    parser.add_argument("--watchdog-pids", default="", help="Space/comma-separated watchdog PIDs discovered by status.sh")
    parser.add_argument("--proxy-pids", default="", help="Space/comma-separated proxy PIDs discovered by status.sh")
    parser.add_argument("--runner-pids", default="", help="Space/comma-separated runner PIDs discovered by status.sh")
    parser.add_argument(
        "--json",
        action="store_true",
        help="With --hygiene or --status, print the result as JSON",
    )
    args = parser.parse_args()

    cfg = runner.load_json(pathlib.Path(args.config), {})

    if args.status:
        all_projects = [
            proj for proj in cfg.get("projects", []) if isinstance(proj, dict)
        ]
        if args.project:
            projects = [
                proj for proj in all_projects if proj.get("name") == args.project
            ]
            if not projects:
                print(
                    f"Project '{args.project}' not found in {args.config}",
                    file=sys.stderr,
                )
                return 2
        else:
            projects = all_projects
        state_path = pathlib.Path(args.state) if args.state else runner.STATE_PATH
        state = runner.load_json(
            state_path, {"projects": {}, "daily_usage": {}, "idle_notified": False}
        )
        if not isinstance(state, dict):
            state = {"projects": {}, "daily_usage": {}, "idle_notified": False}
        proxy_url = (
            args.proxy_url
            or cfg.get("proxy_url")
            or runner.DEFAULT_PROXY_URL
        )
        health = runner.check_proxy_health(proxy_url, timeout=2.0)
        processes = summarize_processes(
            args.watchdog_pids, args.proxy_pids, args.runner_pids
        )
        logs_dir = pathlib.Path(args.logs_dir) if args.logs_dir else runner.LOGS_DIR
        report = collect_status_report(
            cfg,
            state,
            projects=projects,
            processes=processes,
            proxy_health=health,
            logs_dir=logs_dir,
            base_dir=BASE_DIR,
        )
        if args.json:
            print(json.dumps(report, indent=2))
        else:
            print(format_status_report(report))
        return 0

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
        reconcile_report, conflict_lines = collect_project_conflicts(proj, cfg, state)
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
