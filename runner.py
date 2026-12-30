#!/usr/bin/env python3
"""Persistent sequential Orchestrator -> Coder -> Reviewer -> Git(staging) runner.

Uses OpenCode CLI (`opencode run`) routed through the local TokenRouter queueing proxy
(http://127.0.0.1:47821/v1) so 429s wait patiently instead of stopping work.

Task selection order per project:
1. First pending task in the project's FIFO tasks.json queue
   (`tasks_file` in projects.json, else `queues/<project>.json`, else `<repo>/tasks.json`).
2. Fallback to `tr-orchestrator` on the repo roadmap ONLY when the queue is empty
   and the repo has not already been marked `idle_none` at the current HEAD/roadmap state.

Zero AGY quota used by default; OpenCode free fallbacks are strictly capped per day.
"""

from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import pathlib
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any

BASE_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "projects.json"
STATE_PATH = BASE_DIR / "state" / "state.json"
LOGS_DIR = BASE_DIR / "logs"
QUEUES_DIR = BASE_DIR / "queues"
GIT_GUARD = BASE_DIR / "git_push_staging.sh"
OPENCODE_BIN = os.environ.get("OPENCODE_BIN", "/Users/christopherpaul/.opencode/bin/opencode")
PLANNING_DOCS = ("ROADMAP.md", "roadmap.md", "PRIORITIES.md", "priorities.md", "TODO.md", "TASKS.md")


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def today_str() -> str:
    return dt.date.today().isoformat()


def log(msg: str) -> None:
    line = f"[{now_iso()}] {msg}"
    print(line, flush=True)
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    with (LOGS_DIR / "runner.log").open("a", encoding="utf-8") as f:
        f.write(line + "\n")


def notify_macos(title: str, message: str) -> None:
    try:
        safe_title = title.replace('"', '\\"')
        safe_msg = message.replace('"', '\\"')
        subprocess.run(
            ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
            check=False,
            capture_output=True,
            timeout=10,
        )
    except Exception as exc:
        log(f"macOS notification failed: {exc}")


def load_json(path: pathlib.Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_atomic(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


def save_state(state: dict[str, Any]) -> None:
    save_json_atomic(STATE_PATH, state)


def check_proxy_health(proxy_url: str) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(f"{proxy_url.rstrip('/')}/health", timeout=5) as resp:
            return json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError):
        return None


def wait_for_proxy(proxy_url: str, max_wait_sec: int = 30) -> bool:
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        if check_proxy_health(proxy_url):
            return True
        time.sleep(2)
    return False


def run_cmd(cmd: list[str] | str, cwd: pathlib.Path, timeout: int, shell: bool = False) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        shell=shell,
        text=True,
        capture_output=True,
        timeout=timeout,
    )


def git_branch(repo: pathlib.Path) -> str:
    r = run_cmd(["git", "branch", "--show-current"], repo, 15)
    return r.stdout.strip()


def git_head(repo: pathlib.Path) -> str:
    r = run_cmd(["git", "rev-parse", "HEAD"], repo, 15)
    return r.stdout.strip() if r.returncode == 0 else ""


def git_is_dirty(repo: pathlib.Path) -> bool:
    r = run_cmd(["git", "status", "--porcelain"], repo, 15)
    return bool(r.stdout.strip())


def planning_docs_signature(repo: pathlib.Path) -> str:
    h = hashlib.sha256()
    for fname in PLANNING_DOCS:
        p = repo / fname
        if p.is_file():
            try:
                st = p.stat()
                h.update(f"{fname}:{st.st_size}:{int(st.st_mtime)}|".encode("utf-8"))
            except OSError:
                continue
    return h.hexdigest()[:16]


def slugify_task_id(text: str) -> str:
    return re.sub(r"[^a-zA-Z0-9_-]+", "-", text).strip("-").lower()[:48] or "task"


def resolve_queue_path(proj: dict[str, Any], cfg: dict[str, Any]) -> pathlib.Path:
    if proj.get("tasks_file"):
        return pathlib.Path(proj["tasks_file"]).expanduser()
    queues_dir = pathlib.Path(cfg.get("queues_dir", str(QUEUES_DIR))).expanduser()
    central = queues_dir / f"{proj['name']}.json"
    if central.exists():
        return central
    in_repo = pathlib.Path(proj["path"]) / "tasks.json"
    if in_repo.exists():
        return in_repo
    return central


def load_queue(qpath: pathlib.Path) -> list[Any]:
    if not qpath.exists():
        return []
    data = json.loads(qpath.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data
    if isinstance(data, dict) and isinstance(data.get("tasks"), list):
        return data["tasks"]
    raise ValueError(f"Queue file {qpath} must be a JSON list or {{\"tasks\": [...]}}")


def save_queue(qpath: pathlib.Path, items: list[Any]) -> None:
    save_json_atomic(qpath, items)


def normalize_task(entry: Any, proj: dict[str, Any]) -> dict[str, Any]:
    if isinstance(entry, str):
        title = entry.strip()
        return {
            "task_id": slugify_task_id(title),
            "title": title,
            "instructions": title,
            "acceptance_criteria": [],
            "files_to_check": [],
            "test_cmd": proj.get("test_cmd", ""),
            "status": "pending",
        }
    title = str(entry.get("title") or entry.get("task_id") or "task").strip()
    tid = slugify_task_id(str(entry.get("task_id") or title))
    return {
        "task_id": tid,
        "title": title,
        "instructions": str(entry.get("instructions") or title),
        "acceptance_criteria": list(entry.get("acceptance_criteria") or []),
        "files_to_check": list(entry.get("files_to_check") or []),
        "test_cmd": str(entry.get("test_cmd") or proj.get("test_cmd") or "").strip(),
        "status": str(entry.get("status") or "pending"),
    }


def pop_next_queued_task(
    qpath: pathlib.Path, proj: dict[str, Any], pstate: dict[str, Any]
) -> tuple[int, dict[str, Any], list[Any]] | None:
    if not qpath.exists():
        return None
    items = load_queue(qpath)
    completed_ids = {t.get("task_id") for t in pstate.get("completed", [])}
    blocked_ids = {t.get("task_id") for t in pstate.get("blocked", [])}
    for idx, raw in enumerate(items):
        nt = normalize_task(raw, proj)
        if nt["status"] == "pending" and nt["task_id"] not in completed_ids and nt["task_id"] not in blocked_ids:
            return idx, nt, items
    return None


def update_queue_item_status(
    qpath: pathlib.Path,
    idx: int,
    proj: dict[str, Any],
    status: str,
    extra: dict[str, Any] | None = None,
) -> None:
    if not qpath.exists():
        return
    items = load_queue(qpath)
    if idx < 0 or idx >= len(items):
        return
    nt = normalize_task(items[idx], proj)
    nt["status"] = status
    nt["updated_at"] = now_iso()
    if extra:
        nt.update(extra)
    items[idx] = nt
    save_queue(qpath, items)


def should_skip_idle_orchestrator(
    repo: pathlib.Path, pstate: dict[str, Any], cfg: dict[str, Any]
) -> tuple[bool, str]:
    if pstate.get("last_status") != "idle_none":
        return False, ""
    head = git_head(repo)
    docs_sig = planning_docs_signature(repo)
    idle_head = pstate.get("idle_head")
    idle_docs_sig = pstate.get("idle_docs_sig")
    if not idle_head or head != idle_head:
        return False, ""
    if idle_docs_sig is not None and docs_sig != idle_docs_sig:
        return False, ""

    recheck_sec = int(cfg.get("idle_recheck_sec", 0))
    if recheck_sec > 0 and pstate.get("idle_since"):
        try:
            since = dt.datetime.fromisoformat(pstate["idle_since"])
            elapsed = (dt.datetime.now(since.tzinfo) - since).total_seconds()
            if elapsed >= recheck_sec:
                return False, ""
            return True, f"HEAD {head[:8]} & docs unchanged (recheck in {int(recheck_sec - elapsed)}s)"
        except ValueError:
            pass
    return True, f"HEAD {head[:8]} & roadmap unchanged since idle_none"


def extract_json_object(text: str) -> dict[str, Any] | None:
    text = text.strip()
    try:
        obj = json.loads(text)
        if isinstance(obj, dict):
            return obj
    except json.JSONDecodeError:
        pass

    fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
    for block in reversed(fenced):
        try:
            obj = json.loads(block)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            continue

    decoder = json.JSONDecoder()
    best: dict[str, Any] | None = None
    for i, ch in enumerate(text):
        if ch != "{":
            continue
        try:
            obj, _ = decoder.raw_decode(text[i:])
            if isinstance(obj, dict) and ("action" in obj or "verdict" in obj):
                best = obj
        except json.JSONDecodeError:
            continue
    return best


def is_opencode_free_model(model: str) -> bool:
    return model.startswith("opencode/")


def pick_models(cfg: dict[str, Any], state: dict[str, Any]) -> list[str]:
    models = [cfg["primary_model"]]
    daily = state.setdefault("daily_usage", {})
    day_key = today_str()
    opencode_used = daily.get(day_key, {}).get("opencode_free_calls", 0)
    cap = int(cfg.get("max_opencode_free_calls_per_day", 30))

    for fb in cfg.get("fallback_models", []):
        if fb in models:
            continue
        if is_opencode_free_model(fb) and opencode_used >= cap:
            continue
        models.append(fb)
    return models


def record_model_call(state: dict[str, Any], model: str) -> None:
    daily = state.setdefault("daily_usage", {})
    day = daily.setdefault(today_str(), {"total_calls": 0, "opencode_free_calls": 0, "by_model": {}})
    day["total_calls"] = day.get("total_calls", 0) + 1
    if is_opencode_free_model(model):
        day["opencode_free_calls"] = day.get("opencode_free_calls", 0) + 1
    by_m = day.setdefault("by_model", {})
    by_m[model] = by_m.get(model, 0) + 1
    save_state(state)


def invoke_opencode(
    repo: pathlib.Path,
    agent: str,
    prompt: str,
    cfg: dict[str, Any],
    state: dict[str, Any],
    label: str,
) -> tuple[bool, str, str]:
    """Run OpenCode agent with fallback chain; proxy.py handles transient 429 retries."""
    timeout = int(cfg.get("opencode_timeout_sec", 1800))
    models = pick_models(cfg, state)

    last_out = ""
    for model in models:
        record_model_call(state, model)
        cmd = [
            OPENCODE_BIN,
            "run",
            "--standalone",
            "--auto",
            "--archived",
            "--agent",
            agent,
            "-m",
            model,
            "--title",
            label,
            prompt,
        ]
        log(f"[{repo.name}] invoking {agent} ({model}) for {label}")
        try:
            proc = run_cmd(cmd, repo, timeout)
            output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
            last_out = output

            step_log = LOGS_DIR / f"{repo.name}-{label}.log"
            step_log.write_text(f"MODEL: {model}\nRC: {proc.returncode}\n\n{output}", encoding="utf-8")

            if proc.returncode == 0 and output.strip():
                return True, output, model

            lower = output.lower()
            log(f"[{repo.name}] {agent} failed (rc={proc.returncode}) on {model}; trying next fallback if available")
            if "401" in lower or "invalid api key" in lower or "unauthorized" in lower:
                log(f"[{repo.name}] auth error detected on {model}")
        except subprocess.TimeoutExpired:
            last_out = f"Timed out after {timeout}s on {model}"
            log(f"[{repo.name}] TIMEOUT on {agent} ({model}) after {timeout}s")

    return False, last_out, models[-1]


def ask_orchestrator(
    repo: pathlib.Path,
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    pstate: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None]:
    name = proj["name"]
    expected_branch = proj.get("branch", "staging")
    completed_ids = [t.get("task_id") for t in pstate.get("completed", [])[-30:]]
    blocked_ids = [t.get("task_id") for t in pstate.get("blocked", [])[-30:]]
    orch_prompt = (
        f"Project: {name}\n"
        f"Branch: {expected_branch}\n"
        f"Default test_cmd: {proj.get('test_cmd', '')}\n"
        f"Already completed task_ids (do NOT repeat): {json.dumps(completed_ids)}\n"
        f"Blocked task_ids (do NOT repeat): {json.dumps(blocked_ids)}\n\n"
        "Inspect the repo docs/roadmap/git log and output the single next small task JSON (or action=NONE)."
    )
    ok, out, _ = invoke_opencode(repo, "tr-orchestrator", orch_prompt, cfg, state, "orchestrator")
    if not ok:
        return False, None
    return True, extract_json_object(out)


def stash_blocked_changes(repo: pathlib.Path, task_id: str) -> None:
    patch_file = LOGS_DIR / f"{repo.name}-blocked-{task_id}.patch"
    diff = run_cmd(["git", "diff"], repo, 30).stdout
    if diff:
        patch_file.write_text(diff, encoding="utf-8")
    r = run_cmd(["git", "stash", "push", "-u", "-m", f"tr-blocked-{task_id}"], repo, 30)
    log(f"[{repo.name}] stashed blocked changes for {task_id} (rc={r.returncode}); patch saved at {patch_file.name}")


def run_project_cycle(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    dry_run: bool,
    no_push: bool,
    allow_dirty: bool,
    force_orchestrator: bool = False,
) -> str:
    name = proj["name"]
    repo = pathlib.Path(proj["path"])
    expected_branch = proj.get("branch", "staging")
    pstate = state.setdefault("projects", {}).setdefault(
        name, {"completed": [], "blocked": [], "last_run": None, "last_status": "idle"}
    )
    pstate["last_run"] = now_iso()

    if not repo.exists():
        pstate["last_status"] = "missing_path"
        save_state(state)
        log(f"[{name}] SKIP: path does not exist: {repo}")
        return "skip"

    branch = git_branch(repo)
    if branch != expected_branch:
        pstate["last_status"] = f"wrong_branch:{branch}"
        save_state(state)
        log(f"[{name}] SKIP: on branch '{branch}', expected '{expected_branch}'")
        return "skip"

    if not allow_dirty and git_is_dirty(repo):
        pstate["last_status"] = "dirty_worktree"
        save_state(state)
        log(f"[{name}] SKIP: working tree is dirty (commit/stash WIP first or pass --allow-dirty)")
        return "skip"

    qpath = resolve_queue_path(proj, cfg)
    queued = pop_next_queued_task(qpath, proj, pstate)

    if dry_run:
        if queued:
            _, nt, _ = queued
            src_desc = f"FIFO queue '{nt['task_id']}'"
        else:
            idle_skip, idle_reason = should_skip_idle_orchestrator(repo, pstate, cfg)
            src_desc = f"IDLE ({idle_reason})" if (idle_skip and not force_orchestrator) else "tr-orchestrator (roadmap)"
        log(
            f"[{name}] DRY RUN OK: branch={branch}, dirty={git_is_dirty(repo)}, "
            f"next={src_desc}, test_cmd='{proj.get('test_cmd', '')}'"
        )
        return "dry_run"

    # 1. Exact FIFO queue first, else fallback to tr-orchestrator on roadmap
    queue_idx: int | None = None
    source = "roadmap"
    if queued:
        queue_idx, plan, _ = queued
        source = "queue"
        log(f"[{name}] POPPED FIFO task from {qpath.name}: {plan['task_id']}: {plan['title']}")
        update_queue_item_status(qpath, queue_idx, proj, "in_progress")
        # Clear any prior idle_none state since new queued work arrived
        pstate.pop("idle_head", None)
        pstate.pop("idle_docs_sig", None)
        pstate.pop("idle_since", None)
    else:
        if not force_orchestrator:
            idle_skip, idle_reason = should_skip_idle_orchestrator(repo, pstate, cfg)
            if idle_skip:
                log(f"[{name}] IDLE skip ({idle_reason}); add a task to {qpath.name} or commit to wake.")
                return "idle"

        ok, plan = ask_orchestrator(repo, proj, cfg, state, pstate)
        if not ok:
            pstate["last_status"] = "orchestrator_failed"
            save_state(state)
            return "retry_later"

        if not plan:
            log(f"[{name}] orchestrator did not return valid JSON; saving raw output and retrying later")
            pstate["last_status"] = "orchestrator_bad_json"
            save_state(state)
            return "retry_later"

        if plan.get("action") == "NONE":
            log(f"[{name}] no pending task: {plan.get('reason', '')}")
            pstate["last_status"] = "idle_none"
            pstate["idle_head"] = git_head(repo)
            pstate["idle_docs_sig"] = planning_docs_signature(repo)
            pstate["idle_since"] = now_iso()
            save_state(state)
            return "idle"

        pstate.pop("idle_head", None)
        pstate.pop("idle_docs_sig", None)
        pstate.pop("idle_since", None)

    task_id = slugify_task_id(str(plan.get("task_id", "task")))
    title = str(plan.get("title", task_id))
    test_cmd = str(plan.get("test_cmd") or proj.get("test_cmd") or "").strip()
    max_rounds = int(cfg.get("max_review_rounds", 3))
    review_issues: list[str] = []

    log(f"[{name}] SELECTED TASK ({source}) {task_id}: {title}")
    pstate["active_task"] = {"task_id": task_id, "title": title, "source": source, "started_at": now_iso(), "round": 0}
    pstate["last_status"] = f"coding:{task_id}"
    save_state(state)

    # 2. Coder <-> Test Gate <-> Reviewer loop
    for rnd in range(1, max_rounds + 1):
        pstate["active_task"]["round"] = rnd
        save_state(state)

        rework_section = ""
        if review_issues:
            rework_section = (
                "\n\nPREVIOUS REVIEW / TEST ISSUES TO FIX:\n"
                + "\n".join(f"- {issue}" for issue in review_issues)
            )

        coder_prompt = (
            f"TASK ID: {task_id}\n"
            f"TITLE: {title}\n"
            f"INSTRUCTIONS:\n{plan.get('instructions', '')}\n\n"
            f"ACCEPTANCE CRITERIA:\n"
            + "\n".join(f"- {c}" for c in plan.get("acceptance_criteria", []))
            + f"\n\nFILES TO CHECK FIRST: {', '.join(plan.get('files_to_check', []))}\n"
            + f"VERIFICATION COMMAND: {test_cmd or '(choose appropriate repo test/lint check)'}"
            + rework_section
        )
        ok, _, _ = invoke_opencode(repo, "tr-coder", coder_prompt, cfg, state, f"coder-{task_id}-r{rnd}")
        if not ok:
            pstate["last_status"] = f"coder_failed:{task_id}"
            if queue_idx is not None:
                update_queue_item_status(qpath, queue_idx, proj, "pending", {"last_error": "coder_failed"})
            save_state(state)
            return "retry_later"

        # Deterministic test gate
        test_summary = "No configured test_cmd."
        tests_passed = True
        if test_cmd:
            log(f"[{name}] running test gate: {test_cmd}")
            try:
                tr = run_cmd(test_cmd, repo, timeout=600, shell=True)
                tests_passed = tr.returncode == 0
                tail = ((tr.stdout or "") + "\n" + (tr.stderr or ""))[-2500:]
                test_summary = f"Command `{test_cmd}` exited with code {tr.returncode}.\n{tail}"
            except subprocess.TimeoutExpired:
                tests_passed = False
                test_summary = f"Command `{test_cmd}` timed out after 600s."

        if not tests_passed:
            review_issues = [f"Test gate failed:\n{test_summary}"]
            log(f"[{name}] test gate FAILED on round {rnd}/{max_rounds}")
            continue

        # Reviewer step
        pstate["last_status"] = f"reviewing:{task_id}:r{rnd}"
        save_state(state)
        rev_prompt = (
            f"Review changes for task {task_id}: {title}\n"
            f"ACCEPTANCE CRITERIA:\n"
            + "\n".join(f"- {c}" for c in plan.get("acceptance_criteria", []))
            + f"\n\nTEST GATE RESULT:\n{test_summary}\n\n"
            "Inspect `git status --short` and `git diff` and output ONLY the verdict JSON."
        )
        ok, rev_out, _ = invoke_opencode(repo, "tr-reviewer", rev_prompt, cfg, state, f"reviewer-{task_id}-r{rnd}")
        if not ok:
            pstate["last_status"] = f"reviewer_failed:{task_id}"
            if queue_idx is not None:
                update_queue_item_status(qpath, queue_idx, proj, "pending", {"last_error": "reviewer_failed"})
            save_state(state)
            return "retry_later"

        verdict = extract_json_object(rev_out)
        if not verdict:
            review_issues = ["Reviewer did not return valid JSON; re-checking task."]
            continue

        if verdict.get("verdict") == "APPROVED":
            commit_msg = str(verdict.get("commit_message") or f"chore({name}): {title}").strip()
            log(f"[{name}] APPROVED on round {rnd}: {commit_msg}")

            if no_push:
                log(f"[{name}] --no-push active; leaving approved changes uncommitted")
                pstate["completed"].append(
                    {"task_id": task_id, "title": title, "source": source, "at": now_iso(), "pushed": False}
                )
                if queue_idx is not None:
                    update_queue_item_status(qpath, queue_idx, proj, "done", {"pushed": False})
                pstate["active_task"] = None
                pstate["last_status"] = f"approved_no_push:{task_id}"
                save_state(state)
                return "done"

            pr = run_cmd([str(GIT_GUARD), str(repo), commit_msg, expected_branch], repo, timeout=120)
            if pr.returncode != 0:
                log(f"[{name}] git-guard FAILED: {pr.stdout} {pr.stderr}")
                pstate["last_status"] = f"git_push_failed:{task_id}"
                if queue_idx is not None:
                    update_queue_item_status(qpath, queue_idx, proj, "blocked", {"last_error": "git_push_failed"})
                save_state(state)
                return "blocked"

            pstate["completed"].append(
                {
                    "task_id": task_id,
                    "title": title,
                    "source": source,
                    "commit_msg": commit_msg,
                    "at": now_iso(),
                    "pushed": True,
                }
            )
            if queue_idx is not None:
                update_queue_item_status(qpath, queue_idx, proj, "done", {"commit_msg": commit_msg, "pushed": True})
            pstate["active_task"] = None
            pstate["last_status"] = f"pushed:{task_id}"
            save_state(state)
            return "done"

        review_issues = [str(x) for x in verdict.get("issues", ["Changes requested"])]
        log(f"[{name}] CHANGES_REQUESTED on round {rnd}/{max_rounds}: {verdict.get('summary', '')}")

    # Exhausted review rounds — stash safely so nothing is lost and keep repo clean
    if not allow_dirty and git_is_dirty(repo):
        stash_blocked_changes(repo, task_id)
    pstate["blocked"].append(
        {"task_id": task_id, "title": title, "source": source, "at": now_iso(), "issues": review_issues[-3:]}
    )
    if queue_idx is not None:
        update_queue_item_status(qpath, queue_idx, proj, "blocked", {"issues": review_issues[-3:]})
    pstate["active_task"] = None
    pstate["last_status"] = f"blocked:{task_id}"
    save_state(state)
    log(f"[{name}] BLOCKED task {task_id} after {max_rounds} rounds; moving on.")
    return "blocked"


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", default=str(CONFIG_PATH))
    parser.add_argument("--project", help="Run only this project name")
    parser.add_argument("--once", action="store_true", help="Run one pass over enabled projects and exit")
    parser.add_argument("--dry-run", action="store_true", help="Validate proxy, repos, queues, and branch state without invoking LLM")
    parser.add_argument("--no-push", action="store_true", help="Skip git commit/push even when APPROVED")
    parser.add_argument("--allow-dirty", action="store_true", help="Allow running on dirty worktrees (not recommended)")
    parser.add_argument(
        "--force-orchestrator",
        action="store_true",
        help="Bypass cached idle_none HEAD/roadmap check and invoke tr-orchestrator anyway",
    )
    args = parser.parse_args()

    cfg = load_json(pathlib.Path(args.config), {})
    state = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
    state.setdefault("idle_notified", False)
    proxy_url = cfg.get("proxy_url", "http://127.0.0.1:47821")

    if not args.dry_run and not wait_for_proxy(proxy_url, max_wait_sec=20):
        log(f"ERROR: TokenRouter queue proxy is not reachable at {proxy_url}/health. Start it with ./start.sh")
        return 1

    if args.dry_run:
        health = check_proxy_health(proxy_url)
        log(f"Proxy health ({proxy_url}): {health if health else 'not running (ok for dry-run)'}")

    projects = [p for p in cfg.get("projects", []) if p.get("enabled", False)]
    if args.project:
        projects = [p for p in cfg.get("projects", []) if p["name"] == args.project]
        if not projects:
            log(f"ERROR: project '{args.project}' not found in {args.config}")
            return 2

    if not projects:
        log("No enabled projects in projects.json.")
        return 0

    while True:
        any_progress = False
        outcomes: list[str] = []
        for proj in projects:
            try:
                outcome = run_project_cycle(
                    proj,
                    cfg,
                    state,
                    dry_run=args.dry_run,
                    no_push=args.no_push,
                    allow_dirty=args.allow_dirty,
                    force_orchestrator=args.force_orchestrator,
                )
                outcomes.append(outcome)
                if outcome == "done":
                    any_progress = True
                    if state.get("idle_notified"):
                        state["idle_notified"] = False
                        save_state(state)
                elif outcome == "blocked":
                    any_progress = True
            except Exception as exc:
                outcomes.append("error")
                log(f"[{proj['name']}] UNHANDLED ERROR: {type(exc).__name__}: {exc}")

            if not args.once and not args.dry_run:
                time.sleep(int(cfg.get("pause_between_tasks_sec", 15)))

        if args.once or args.dry_run:
            break

        # Clear force flag after the first pass so future idle passes stay quiet
        args.force_orchestrator = False

        if not any_progress:
            # Fire macOS notification once on busy -> idle transition when no tasks remain
            all_idle_or_skipped = all(o in {"idle", "skip"} for o in outcomes)
            if all_idle_or_skipped and not state.get("idle_notified", False):
                notify_macos("Orchestrator", "All enabled repos have no pending tasks.")
                state["idle_notified"] = True
                save_state(state)
                log("Transitioned busy -> idle; sent macOS notification.")

            wait_sec = int(cfg.get("pause_when_idle_sec", 300))
            log(f"No progress in pass; sleeping {wait_sec}s before next poll...")
            time.sleep(wait_sec)

    return 0


if __name__ == "__main__":
    sys.exit(main())
