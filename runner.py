#!/usr/bin/env python3
"""Persistent sequential Orchestrator -> Coder -> Reviewer -> Git(staging) runner.

Uses OpenCode CLI (`opencode run`) routed through the local TokenRouter queueing proxy
(http://127.0.0.1:47821/v1) so 429s wait patiently instead of stopping work.

Task selection order per project:
1. First pending task in the project's FIFO tasks.json queue
   (`tasks_file` in projects.json, else `queues/<project>.json`, else `<repo>/tasks.json`).
2. Fallback to `ao-orchestrator` on the repo roadmap ONLY when the queue is empty
   and the repo has not already been marked `idle_none` at the current HEAD/roadmap state.

Zero AGY quota used by default; OpenCode free fallbacks are strictly capped per day.
"""

from __future__ import annotations

import argparse
import contextlib
import datetime as dt
import fcntl
import hashlib
import json
import os
import pathlib
import re
import shutil
import signal
import subprocess
import sys
import time
import urllib.error
import urllib.request
from typing import Any, Iterator

BASE_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "projects.json"
STATE_PATH = BASE_DIR / "state" / "state.json"
STATE_LOCK_PATH = BASE_DIR / "state" / "state.lock"
STOP_SENTINEL = BASE_DIR / "state" / "stop.requested"
LOGS_DIR = BASE_DIR / "logs"
QUEUES_DIR = BASE_DIR / "queues"
GIT_GUARD = BASE_DIR / "git_push_staging.sh"
OPENCODE_BIN = (
    os.environ.get("OPENCODE_BIN")
    or shutil.which("opencode")
    or str(pathlib.Path.home() / ".opencode" / "bin" / "opencode")
)
PLANNING_DOCS = ("ROADMAP.md", "roadmap.md", "PRIORITIES.md", "priorities.md", "TODO.md", "TASKS.md")
PROTECTED_BRANCHES = {"main", "master", "production", "prod"}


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


def notify_desktop(title: str, message: str) -> None:
    try:
        if sys.platform == "darwin" and shutil.which("osascript"):
            safe_title = title.replace('"', '\\"')
            safe_msg = message.replace('"', '\\"')
            subprocess.run(
                ["osascript", "-e", f'display notification "{safe_msg}" with title "{safe_title}"'],
                check=False,
                capture_output=True,
                timeout=10,
            )
        elif sys.platform.startswith("linux") and shutil.which("notify-send"):
            subprocess.run(
                ["notify-send", title, message],
                check=False,
                capture_output=True,
                timeout=10,
            )
    except Exception as exc:
        log(f"Desktop notification failed: {exc}")


notify_macos = notify_desktop


def load_json(path: pathlib.Path, default: Any) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def save_json_atomic(path: pathlib.Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")
    tmp.replace(path)


@contextlib.contextmanager
def state_lock() -> Iterator[None]:
    """Serialize read-modify-write access to state/state.json across runner.py and discover.py."""
    STATE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK_PATH.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def save_state(state: dict[str, Any]) -> None:
    with state_lock():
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


def validate_task_branch(task_branch: str, default_branch: str) -> tuple[bool, str]:
    branch = task_branch.strip()
    if not branch or branch == default_branch:
        return True, ""
    if branch in PROTECTED_BRANCHES:
        return False, f"refusing protected branch '{branch}' as a per-task target"
    chk = subprocess.run(["git", "check-ref-format", "--branch", branch], capture_output=True, text=True)
    if chk.returncode != 0:
        return False, f"invalid git branch name '{branch}'"
    return True, ""


def ensure_task_branch(repo: pathlib.Path, target_branch: str, base_branch: str) -> tuple[bool, bool, str]:
    """Checkout target_branch (creating from origin or base_branch if needed).

    Returns (ok, switched, error_message).
    """
    current = git_branch(repo)
    if current == target_branch:
        return True, False, ""

    local_ref = run_cmd(["git", "rev-parse", "--verify", f"refs/heads/{target_branch}"], repo, 15)
    if local_ref.returncode == 0:
        co = run_cmd(["git", "checkout", target_branch], repo, 30)
        if co.returncode != 0:
            return False, False, (co.stderr or co.stdout).strip()
        return True, True, ""

    remote_ref = run_cmd(["git", "ls-remote", "--exit-code", "--heads", "origin", target_branch], repo, 30)
    if remote_ref.returncode == 0:
        run_cmd(["git", "fetch", "origin", target_branch], repo, 60)
        co = run_cmd(["git", "checkout", "-b", target_branch, "--track", f"origin/{target_branch}"], repo, 30)
        if co.returncode != 0:
            return False, False, (co.stderr or co.stdout).strip()
        return True, True, ""

    base_ref = run_cmd(["git", "rev-parse", "--verify", f"refs/heads/{base_branch}"], repo, 15)
    if base_ref.returncode != 0:
        return False, False, f"base_branch '{base_branch}' does not exist locally"
    co = run_cmd(["git", "checkout", "-b", target_branch, base_branch], repo, 30)
    if co.returncode != 0:
        return False, False, (co.stderr or co.stdout).strip()
    return True, True, ""


def restore_default_branch(repo: pathlib.Path, default_branch: str, name: str) -> None:
    if git_branch(repo) == default_branch:
        return
    if git_is_dirty(repo):
        log(f"[{name}] leaving repo on '{git_branch(repo)}' (worktree has uncommitted changes)")
        return
    co = run_cmd(["git", "checkout", default_branch], repo, 30)
    if co.returncode == 0:
        log(f"[{name}] switched back to default branch '{default_branch}'")
    else:
        log(f"[{name}] WARNING: failed to switch back to '{default_branch}': {(co.stderr or co.stdout).strip()}")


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
    default_branch = str(proj.get("branch") or "staging").strip()
    if isinstance(entry, str):
        title = entry.strip()
        return {
            "task_id": slugify_task_id(title),
            "title": title,
            "instructions": title,
            "acceptance_criteria": [],
            "files_to_check": [],
            "test_cmd": proj.get("test_cmd", ""),
            "branch": "",
            "base_branch": default_branch,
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
        "branch": str(entry.get("branch") or "").strip(),
        "base_branch": str(entry.get("base_branch") or default_branch).strip(),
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


def is_queue_only(proj: dict[str, Any], cfg: dict[str, Any]) -> bool:
    return bool(proj.get("queue_only", cfg.get("queue_only", True)))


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
    for strict in (True, False):
        try:
            obj = json.loads(text, strict=strict)
            if isinstance(obj, dict):
                return obj
        except json.JSONDecodeError:
            pass

        fenced = re.findall(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL)
        for block in reversed(fenced):
            try:
                obj = json.loads(block, strict=strict)
                if isinstance(obj, dict):
                    return obj
            except json.JSONDecodeError:
                continue

        decoder = json.JSONDecoder(strict=strict)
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
        if best is not None:
            return best
    return None


def is_opencode_free_model(model: str) -> bool:
    return model.startswith("opencode/")


def is_rate_limit_error(output: str) -> bool:
    lower = output.lower()
    return any(
        token in lower
        for token in (
            "429",
            "too many requests",
            "rate limit",
            "rate_limit",
            "proxy_provider_cooldown",
            "quota exceeded",
        )
    )


def pick_models(cfg: dict[str, Any], state: dict[str, Any]) -> list[str]:
    primary = cfg["primary_model"]
    models = [primary]
    daily = state.setdefault("daily_usage", {})
    day_key = today_str()
    opencode_used = daily.get(day_key, {}).get("opencode_free_calls", 0)
    cap = int(cfg.get("max_opencode_free_calls_per_day", 30))
    cooldowns = state.get("model_cooldowns", {})
    now_ts = time.time()

    for fb in cfg.get("fallback_models", []):
        if fb in models:
            continue
        if is_opencode_free_model(fb) and opencode_used >= cap:
            continue
        until = float(cooldowns.get(fb, 0) or 0)
        if until > now_ts:
            continue
        models.append(fb)
    return models


def record_model_cooldown(state: dict[str, Any], model: str, seconds: int) -> None:
    if seconds <= 0:
        return
    until = round(time.time() + seconds, 1)
    with state_lock():
        latest = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
        cooldowns = latest.setdefault("model_cooldowns", {})
        cooldowns[model] = max(float(cooldowns.get(model, 0) or 0), until)
        # Prune expired entries
        now_ts = time.time()
        latest["model_cooldowns"] = {k: v for k, v in cooldowns.items() if float(v or 0) > now_ts}
        save_json_atomic(STATE_PATH, latest)
        state["model_cooldowns"] = latest["model_cooldowns"]


def record_model_call(state: dict[str, Any], model: str) -> None:
    """Increment daily usage under state_lock() so concurrent discover.py cannot clobber runner state."""
    day_key = today_str()
    with state_lock():
        latest = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
        daily = latest.setdefault("daily_usage", {})
        day = daily.setdefault(day_key, {"total_calls": 0, "opencode_free_calls": 0, "by_model": {}})
        day["total_calls"] = day.get("total_calls", 0) + 1
        if is_opencode_free_model(model):
            day["opencode_free_calls"] = day.get("opencode_free_calls", 0) + 1
        by_m = day.setdefault("by_model", {})
        by_m[model] = by_m.get(model, 0) + 1
        save_json_atomic(STATE_PATH, latest)
        state["daily_usage"] = latest["daily_usage"]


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
            if model != cfg["primary_model"] and is_rate_limit_error(output):
                cooldown_sec = int(cfg.get("fallback_cooldown_sec", 300))
                record_model_cooldown(state, model, cooldown_sec)
                log(f"[{repo.name}] {agent} hit 429/rate-limit on fallback {model}; cooling down {cooldown_sec}s")
            else:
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
    ok, out, _ = invoke_opencode(repo, "ao-orchestrator", orch_prompt, cfg, state, "orchestrator")
    if not ok:
        return False, None
    return True, extract_json_object(out)


_STOP_SIGNALED = False


def _handle_stop_signal(signum: int, _frame: Any) -> None:
    global _STOP_SIGNALED
    _STOP_SIGNALED = True
    log(f"Received signal {signum}; will exit cleanly after the current step/task finishes.")


def stop_requested() -> bool:
    return _STOP_SIGNALED or STOP_SENTINEL.exists()


def stash_worktree_changes(repo: pathlib.Path, task_id: str, prefix: str = "blocked") -> None:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{repo.name}-{prefix}-{task_id}-{stamp}.patch" if prefix != "blocked" else f"{repo.name}-blocked-{task_id}.patch"
    patch_file = LOGS_DIR / name
    diff = run_cmd(["git", "diff"], repo, 30).stdout
    if diff:
        LOGS_DIR.mkdir(parents=True, exist_ok=True)
        patch_file.write_text(diff, encoding="utf-8")
    r = run_cmd(["git", "stash", "push", "-u", "-m", f"ao-{prefix}-{task_id}"], repo, 30)
    log(f"[{repo.name}] stashed {prefix} changes for {task_id} (rc={r.returncode}); patch saved at {patch_file.name}")


def stash_blocked_changes(repo: pathlib.Path, task_id: str) -> None:
    stash_worktree_changes(repo, task_id, prefix="blocked")


def clamp_commit_header(commit_msg: str, max_len: int = 72) -> str:
    """Keep Conventional Commit header line within max_len chars without breaking body lines."""
    lines = commit_msg.strip().splitlines()
    if not lines:
        return ""
    header = lines[0].strip().rstrip(".")
    if len(header) > max_len:
        cut = header[:max_len]
        if " " in cut:
            word_cut = cut.rsplit(" ", 1)[0].rstrip(" ,;:-.")
            # Prefer word boundary unless it loses too much of the header
            header = word_cut if len(word_cut) >= max_len // 2 else cut.rstrip(" ,;:-.")
        else:
            header = cut.rstrip(" ,;:-.")
    rest = "\n".join(lines[1:])
    return f"{header}\n{rest}".rstrip() if rest.strip() else header


def find_task_stash(repo: pathlib.Path, task_id: str) -> tuple[str, str] | None:
    """Return (stash_ref, subject) for the newest matching ao-/tr- stash for task_id."""
    r = run_cmd(["git", "stash", "list", "--format=%gd%x00%s"], repo, 15)
    if r.returncode != 0 or not r.stdout.strip():
        return None
    suffixes = (
        f"ao-interrupted-{task_id}",
        f"ao-blocked-{task_id}",
        f"tr-interrupted-{task_id}",
        f"tr-blocked-{task_id}",
    )
    for line in r.stdout.splitlines():
        if "\x00" not in line:
            continue
        ref, subj = line.split("\x00", 1)
        subj_clean = subj.strip()
        if any(subj_clean.endswith(s) for s in suffixes):
            return ref.strip(), subj_clean
    return None


def restore_task_stash(repo: pathlib.Path, task_id: str, name: str) -> bool:
    """Safely restore an orphaned stash for task_id when the worktree is clean.

    Uses `git stash apply` first and only drops the stash if apply succeeds.
    On conflict/failure, leaves the stash intact and restores tracked files to HEAD.
    """
    if git_is_dirty(repo):
        return False
    match = find_task_stash(repo, task_id)
    if not match:
        return False
    ref, subj = match
    ap = run_cmd(["git", "stash", "apply", ref], repo, 30)
    if ap.returncode != 0:
        log(f"[{name}] STASH RESTORE FAILED for {task_id} ({ref}: {subj}); keeping stash intact: {(ap.stderr or ap.stdout).strip()[:200]}")
        run_cmd(["git", "reset", "--hard", "HEAD"], repo, 15)
        return False
    dr = run_cmd(["git", "stash", "drop", ref], repo, 15)
    if dr.returncode != 0:
        log(f"[{name}] WARNING: applied {ref} for {task_id} but failed to drop stash: {(dr.stderr or dr.stdout).strip()[:160]}")
    else:
        log(f"[{name}] RESTORED stash {ref} ({subj}) for {task_id}; continuing from saved WIP.")
    return True


def recover_interrupted_state(
    projects: list[dict[str, Any]],
    cfg: dict[str, Any],
    state: dict[str, Any],
    allow_dirty: bool,
) -> None:
    """Recover orphaned active tasks and in_progress queue items after a crash/force-stop.

    Called only after acquiring state/runner.lock, so any active_task or in_progress
    queue entry is guaranteed to belong to a dead runner. Never discards work: dirty
    worktrees are ONLY stashed when that project had an active_task recorded, and a
    diff patch is saved under logs/ first.
    """
    changed = False
    for proj in projects:
        name = proj["name"]
        repo = pathlib.Path(proj["path"])
        expected_branch = proj.get("branch", "staging")
        pstate = state.setdefault("projects", {}).setdefault(
            name, {"completed": [], "blocked": [], "last_run": None, "last_status": "idle"}
        )
        completed_ids = {t.get("task_id") for t in pstate.get("completed", [])}
        blocked_ids = {t.get("task_id") for t in pstate.get("blocked", [])}

        # 1. Recover any orphaned in_progress queue items
        qpath = resolve_queue_path(proj, cfg)
        if qpath.exists():
            try:
                items = load_queue(qpath)
                q_changed = False
                for idx, raw in enumerate(items):
                    nt = normalize_task(raw, proj)
                    if nt["status"] == "in_progress":
                        if nt["task_id"] in completed_ids:
                            nt["status"] = "done"
                            log(f"[{name}] RECOVERY: queue task '{nt['task_id']}' already completed; marked done.")
                        elif nt["task_id"] in blocked_ids:
                            nt["status"] = "blocked"
                            log(f"[{name}] RECOVERY: queue task '{nt['task_id']}' already blocked; marked blocked.")
                        else:
                            nt["status"] = "pending"
                            nt["last_error"] = "interrupted_before_completion"
                            nt["recovered_at"] = now_iso()
                            log(f"[{name}] RECOVERY: reset interrupted queue task '{nt['task_id']}' from in_progress -> pending.")
                        nt["updated_at"] = now_iso()
                        items[idx] = nt
                        q_changed = True
                if q_changed:
                    save_queue(qpath, items)
            except Exception as exc:
                log(f"[{name}] RECOVERY WARNING: failed to inspect queue {qpath}: {exc}")

        # 2. Recover orphaned active_task & safely stash its WIP if worktree is dirty
        active = pstate.get("active_task")
        if active:
            tid = slugify_task_id(str(active.get("task_id", "task")))
            active_branch = str(active.get("branch") or expected_branch)
            if not allow_dirty and repo.exists() and git_branch(repo) == active_branch and git_is_dirty(repo):
                stash_worktree_changes(repo, tid, prefix="interrupted")
                if active_branch != expected_branch:
                    restore_default_branch(repo, expected_branch, name)
            else:
                log(f"[{name}] RECOVERY: cleared orphaned active_task '{tid}' (worktree clean or skipped).")
            pstate["active_task"] = None
            pstate["last_status"] = f"recovered:{tid}"
            changed = True

    if changed:
        save_state(state)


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
    queue_only = is_queue_only(proj, cfg)

    if dry_run:
        if queued:
            _, nt, _ = queued
            task_br = nt.get("branch") or expected_branch
            br_note = f" on branch '{task_br}'" if task_br != expected_branch else ""
            src_desc = f"FIFO queue '{nt['task_id']}'{br_note}"
        elif queue_only:
            src_desc = f"IDLE (queue-only mode; {qpath.name} has no pending tasks)"
        else:
            idle_skip, idle_reason = should_skip_idle_orchestrator(repo, pstate, cfg)
            src_desc = f"IDLE ({idle_reason})" if (idle_skip and not force_orchestrator) else "ao-orchestrator (roadmap)"
        log(
            f"[{name}] DRY RUN OK: branch={branch}, dirty={git_is_dirty(repo)}, "
            f"queue_only={queue_only}, next={src_desc}, test_cmd='{proj.get('test_cmd', '')}'"
        )
        return "dry_run"

    # 1. Exact FIFO queue first, else go idle in queue-only mode (or fallback to ao-orchestrator)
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
    elif queue_only:
        if pstate.get("last_status") != "idle_queue_empty":
            pstate["last_status"] = "idle_queue_empty"
            save_state(state)
        log(f"[{name}] IDLE (queue-only mode; {qpath.name} has no pending tasks; run discover.py to find more).")
        return "idle"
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
    target_branch = str(plan.get("branch") or expected_branch).strip()
    base_branch = str(plan.get("base_branch") or expected_branch).strip()
    switched_branch = False

    valid_br, br_err = validate_task_branch(target_branch, expected_branch)
    if not valid_br:
        log(f"[{name}] BLOCKED task {task_id}: {br_err}")
        pstate["blocked"].append(
            {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "issues": [br_err]}
        )
        if queue_idx is not None:
            update_queue_item_status(qpath, queue_idx, proj, "blocked", {"last_error": br_err, "branch": target_branch})
        pstate["last_status"] = f"blocked:{task_id}"
        save_state(state)
        return "blocked"

    if target_branch != branch:
        ok_br, switched_branch, co_err = ensure_task_branch(repo, target_branch, base_branch)
        if not ok_br:
            log(f"[{name}] BLOCKED task {task_id}: failed to checkout branch '{target_branch}': {co_err}")
            pstate["blocked"].append(
                {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "issues": [co_err]}
            )
            if queue_idx is not None:
                update_queue_item_status(qpath, queue_idx, proj, "blocked", {"last_error": co_err, "branch": target_branch})
            pstate["last_status"] = f"blocked:{task_id}"
            save_state(state)
            return "blocked"
        log(f"[{name}] switched to task branch '{target_branch}' (base '{base_branch}')")

    max_rounds = int(cfg.get("max_review_rounds", 3))
    review_issues: list[str] = []

    log(f"[{name}] SELECTED TASK ({source}) {task_id} on branch '{target_branch}': {title}")
    pstate["active_task"] = {
        "task_id": task_id,
        "title": title,
        "source": source,
        "branch": target_branch,
        "started_at": now_iso(),
        "round": 0,
    }
    pstate["last_status"] = f"coding:{task_id}"
    save_state(state)

    restored_from_stash = restore_task_stash(repo, task_id, name) if not allow_dirty else False

    # 2. Coder <-> Test Gate <-> Reviewer loop
    for rnd in range(1, max_rounds + 1):
        pstate["active_task"]["round"] = rnd
        save_state(state)

        restored_section = ""
        if restored_from_stash and rnd == 1:
            restored_section = (
                "\n\nRESTORED WIP FROM PREVIOUS INTERRUPTED RUN:\n"
                "Previous edits for this task were automatically restored from git stash. "
                "Inspect `git status --short` and `git diff` first, reuse valid changes, "
                "finish anything incomplete, and re-run the verification command."
            )

        rework_section = ""
        if review_issues:
            rework_section = (
                "\n\nPREVIOUS REVIEW / TEST ISSUES TO FIX:\n"
                + "\n".join(f"- {issue}" for issue in review_issues)
            )

        coder_prompt = (
            f"TASK ID: {task_id}\n"
            f"TITLE: {title}\n"
            f"TARGET BRANCH: {target_branch}\n"
            f"INSTRUCTIONS:\n{plan.get('instructions', '')}\n\n"
            f"ACCEPTANCE CRITERIA:\n"
            + "\n".join(f"- {c}" for c in plan.get("acceptance_criteria", []))
            + f"\n\nFILES TO CHECK FIRST: {', '.join(plan.get('files_to_check', []))}\n"
            + f"VERIFICATION COMMAND: {test_cmd or '(choose appropriate repo test/lint check)'}"
            + restored_section
            + rework_section
        )
        ok, _, _ = invoke_opencode(repo, "ao-coder", coder_prompt, cfg, state, f"coder-{task_id}-r{rnd}")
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
            f"Review changes for task {task_id} on branch '{target_branch}': {title}\n"
            f"ACCEPTANCE CRITERIA:\n"
            + "\n".join(f"- {c}" for c in plan.get("acceptance_criteria", []))
            + f"\n\nTEST GATE RESULT:\n{test_summary}\n\n"
            "Inspect `git status --short` and `git diff` and output ONLY the verdict JSON."
        )
        ok, rev_out, _ = invoke_opencode(repo, "ao-reviewer", rev_prompt, cfg, state, f"reviewer-{task_id}-r{rnd}")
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
            raw_commit_msg = str(verdict.get("commit_message") or f"chore({name}): {title}").strip()
            commit_msg = clamp_commit_header(raw_commit_msg, 72)
            if commit_msg != raw_commit_msg:
                log(f"[{name}] clamped commit header ({len(raw_commit_msg.splitlines()[0])} -> {len(commit_msg.splitlines()[0])} chars): {commit_msg.splitlines()[0]}")
            log(f"[{name}] APPROVED on round {rnd}: {commit_msg}")

            if no_push:
                log(f"[{name}] --no-push active; leaving approved changes uncommitted on '{target_branch}'")
                pstate["completed"].append(
                    {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "pushed": False}
                )
                if queue_idx is not None:
                    update_queue_item_status(qpath, queue_idx, proj, "done", {"branch": target_branch, "pushed": False})
                pstate["active_task"] = None
                pstate["last_status"] = f"approved_no_push:{task_id}"
                save_state(state)
                return "done"

            pr = run_cmd([str(GIT_GUARD), str(repo), commit_msg, target_branch], repo, timeout=120)
            if pr.returncode != 0:
                guard_out = f"{pr.stdout} {pr.stderr}".strip()
                log(f"[{name}] git-guard FAILED: {guard_out}")
                if rnd < max_rounds and any(k in guard_out.lower() for k in ("commit-msg", "commitlint", "header-max-length")):
                    review_issues = [f"Commit hook rejected message '{commit_msg.splitlines()[0]}': {guard_out[-800:]}"]
                    log(f"[{name}] retrying after commit-msg hook rejection on round {rnd}/{max_rounds}")
                    continue
                if not allow_dirty and git_is_dirty(repo):
                    stash_blocked_changes(repo, task_id)
                pstate["last_status"] = f"git_push_failed:{task_id}"
                if queue_idx is not None:
                    update_queue_item_status(qpath, queue_idx, proj, "blocked", {"branch": target_branch, "last_error": "git_push_failed"})
                pstate["active_task"] = None
                save_state(state)
                if switched_branch:
                    restore_default_branch(repo, expected_branch, name)
                return "blocked"

            pstate["completed"].append(
                {
                    "task_id": task_id,
                    "title": title,
                    "source": source,
                    "branch": target_branch,
                    "commit_msg": commit_msg,
                    "at": now_iso(),
                    "pushed": True,
                }
            )
            if queue_idx is not None:
                update_queue_item_status(qpath, queue_idx, proj, "done", {"branch": target_branch, "commit_msg": commit_msg, "pushed": True})
            pstate["active_task"] = None
            pstate["last_status"] = f"pushed:{task_id}"
            save_state(state)
            if switched_branch:
                restore_default_branch(repo, expected_branch, name)
            return "done"

        review_issues = [str(x) for x in verdict.get("issues", ["Changes requested"])]
        log(f"[{name}] CHANGES_REQUESTED on round {rnd}/{max_rounds}: {verdict.get('summary', '')}")

    # Exhausted review rounds — stash safely so nothing is lost and keep repo clean
    if not allow_dirty and git_is_dirty(repo):
        stash_blocked_changes(repo, task_id)
    if switched_branch:
        restore_default_branch(repo, expected_branch, name)
    pstate["blocked"].append(
        {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "issues": review_issues[-3:]}
    )
    if queue_idx is not None:
        update_queue_item_status(qpath, queue_idx, proj, "blocked", {"branch": target_branch, "issues": review_issues[-3:]})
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
        help="Bypass cached idle_none HEAD/roadmap check and invoke ao-orchestrator anyway",
    )
    args = parser.parse_args()

    cfg = load_json(pathlib.Path(args.config), {})
    state = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
    state.setdefault("idle_notified", False)
    proxy_url = cfg.get("proxy_url", "http://127.0.0.1:47821")

    lock_fh = None
    if not args.dry_run:
        lock_path = BASE_DIR / "state" / "runner.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = lock_path.open("a+", encoding="utf-8")
        try:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            log("ERROR: another runner.py instance is already running (state/runner.lock held); exiting.")
            return 1
        lock_fh.seek(0)
        lock_fh.truncate()
        lock_fh.write(f"{os.getpid()}\n")
        lock_fh.flush()
        signal.signal(signal.SIGTERM, _handle_stop_signal)
        signal.signal(signal.SIGINT, _handle_stop_signal)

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

    if not args.dry_run:
        recover_interrupted_state(projects, cfg, state, allow_dirty=args.allow_dirty)

    while True:
        if not args.once and not args.dry_run and stop_requested():
            log("Graceful stop requested; exiting cleanly before next pass.")
            break
        any_progress = False
        outcomes: list[str] = []
        for proj in projects:
            if not args.once and not args.dry_run and stop_requested():
                log("Graceful stop requested; exiting cleanly before next project.")
                break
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
                if stop_requested():
                    log("Graceful stop requested; finished current task cleanly, exiting.")
                    break
                time.sleep(int(cfg.get("pause_between_tasks_sec", 15)))

        if args.once or args.dry_run or stop_requested():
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
            for _ in range(wait_sec):
                if stop_requested():
                    log("Graceful stop requested during idle sleep; exiting cleanly.")
                    return 0
                time.sleep(1)

    return 0


if __name__ == "__main__":
    sys.exit(main())
