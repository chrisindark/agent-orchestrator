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
import fnmatch
import hashlib
import http.client
import json
import os
import pathlib
import re
import select
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Iterator, NamedTuple

BASE_DIR = pathlib.Path(__file__).resolve().parent
CONFIG_PATH = BASE_DIR / "projects.json"
STATE_PATH = BASE_DIR / "state" / "state.json"
STATE_LOCK_PATH = BASE_DIR / "state" / "state.lock"
HISTORY_PATH = BASE_DIR / "state" / "history.jsonl"
STOP_SENTINEL = BASE_DIR / "state" / "stop.requested"
LOGS_DIR = BASE_DIR / "logs"
QUEUES_DIR = BASE_DIR / "queues"
GIT_GUARD = BASE_DIR / "git_push_staging.sh"
GIT_GUARD_NO_CHANGES_EXIT = 3
GIT_GUARD_PUSH_PENDING_EXIT = 4
GIT_GUARD_REBASE_CONFLICT_EXIT = 5
GIT_GUARD_DEFAULT_TIMEOUT_SEC = 600
GIT_GUARD_OUTPUT_MAX_CHARS = 800
DEFAULT_PUSH_RETRY_MAX_ATTEMPTS = 3
DEFAULT_PUSH_RETRY_BACKOFF_SEC = 30
DEFAULT_PUSH_RETRY_MAX_BACKOFF_SEC = 900
DEFAULT_OPENCODE_TIMEOUT_SEC = 1800
DEFAULT_PROXY_URL = "http://127.0.0.1:47821"
DEFAULT_PROXY_HEALTH_TIMEOUT_SEC = 1.0
DEFAULT_PROXY_HEALTH_CACHE_SEC = 5.0
_PROXY_MODEL_COOLDOWNS_KEY = "_proxy_model_cooldowns"
_PROXY_HEALTH_CACHE: dict[str, dict[str, Any]] = {}
_PROXY_HEALTH_CACHE_LOCK = threading.Lock()
DEFAULT_ROLE_TIMEOUT_SEC = {"coder": 900, "reviewer": 300, "orchestrator": 300}
DEFAULT_PAUSE_ON_BATTERY_PCT = 20.0
_EARLY_ABORT_RATE_LIMIT_HITS = 3
_EARLY_ABORT_POLL_SEC = 0.1
_PROCESS_GROUP_TERM_GRACE_SEC = 0.5
_GUARD_RESULT_PREFIX = "[git-guard] RESULT:"
_ANSI_ESCAPE_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]|\x1b[@-Z\\-_]")
_GUARD_HARD_REFUSAL_MARKERS = (
    "refusing push",
    "refusing commit",
    "no 'origin' remote",
    "rebase conflict",
    "sensitive or local-tool files",
    "potential secret token",
    "gitleaks detected",
    "secret detected",
)
OPENCODE_BIN = (
    os.environ.get("OPENCODE_BIN")
    or shutil.which("opencode")
    or str(pathlib.Path.home() / ".opencode" / "bin" / "opencode")
)
PLANNING_DOCS = ("ROADMAP.md", "roadmap.md", "PRIORITIES.md", "priorities.md", "TODO.md", "TASKS.md")
PROTECTED_BRANCHES = {"main", "master", "production", "prod"}
_LOG_MAX_BYTES = 5 * 1024 * 1024
_LOG_BACKUP_COUNT = 3
_CORE_LOG_PREFIXES = ("runner.log", "proxy.log", "watchdog.log")
_EXTERNAL_CORE_LOG_NAMES = ("proxy.log", "watchdog.log")
_LOGGER_LOCK = threading.RLock()
_STATE_MEM_LOCK = threading.RLock()
_LAST_LOGGED_SKIP_LOCK = threading.Lock()
_QUEUE_THREAD_LOCKS_GUARD = threading.Lock()
_QUEUE_THREAD_LOCKS: dict[str, threading.Lock] = {}
_GUARD_RECHECK_SEC = 60
_FALLBACK_POLL_SEC = 0.25
_STOP_POLL_SEC = 0.1
_WORKER_RESTART_INITIAL_BACKOFF_SEC = 0.5
_WORKER_RESTART_MAX_BACKOFF_SEC = 30.0
_WORKER_MAX_RESTARTS = 3
EXIT_MAX_TASKS = 10
_LAST_LOGGED_SKIP: dict[str, str] = {}


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def iso_after_seconds(seconds: float) -> str:
    when = dt.datetime.now(dt.timezone.utc) + dt.timedelta(seconds=max(0.0, float(seconds)))
    return when.astimezone().isoformat(timespec="seconds")


def push_pending_is_due(marker: dict[str, Any]) -> tuple[bool, str]:
    """Return (is_due, next_retry_at_raw) for a push-pending marker."""
    raw = marker.get("next_retry_at")
    if not raw:
        return True, ""
    try:
        due_at = dt.datetime.fromisoformat(str(raw))
    except (TypeError, ValueError):
        return True, str(raw)
    now = dt.datetime.now(dt.timezone.utc).astimezone()
    if due_at.tzinfo is None:
        due_at = due_at.replace(tzinfo=now.tzinfo)
    return now >= due_at, str(raw)


def push_retry_delay_sec(retry_cfg: dict[str, int], attempts: int) -> float:
    base = max(0, int(retry_cfg.get("backoff_sec", 0) or 0))
    if base <= 0:
        return 0.0
    cap = max(base, int(retry_cfg.get("max_backoff_sec", base) or base))
    delay = base * (2 ** max(0, int(attempts) - 1))
    return float(min(delay, cap))


def today_str() -> str:
    return dt.date.today().isoformat()


def _cfg_int(cfg: dict[str, Any], key: str, default: int) -> int:
    try:
        value = cfg.get(key, default)
        return default if value is None else int(value)
    except (TypeError, ValueError):
        return default


def _cfg_float(cfg: dict[str, Any], key: str, default: float) -> float:
    value = cfg.get(key)
    if value is None or value == "":
        return float(default)
    try:
        return float(value)
    except (TypeError, ValueError):
        return float(default)


def resolve_max_parallel_repos(
    cfg: dict[str, Any], cli_override: int | None, enabled_count: int
) -> int:
    """Resolve effective repo parallelism: 0 means all enabled projects, default 1."""
    raw = cli_override if cli_override is not None else _cfg_int(cfg, "max_parallel_repos", 1)
    if raw < 0:
        raw = 1
    if enabled_count <= 0:
        return 1
    if raw == 0:
        return enabled_count
    return min(raw, enabled_count)


def _shift_log_backups(log_path: pathlib.Path) -> None:
    """Shift ``<log>.N`` backups upward, dropping the oldest."""
    for idx in range(_LOG_BACKUP_COUNT, 1, -1):
        src = log_path.with_name(f"{log_path.name}.{idx - 1}")
        if src.exists():
            os.replace(src, log_path.with_name(f"{log_path.name}.{idx}"))


def _rotate_log_if_needed(log_path: pathlib.Path) -> bool:
    """Rename-rotate a log whose writers reopen it per write (e.g. runner.log).

    Caller must hold the log's lock. Returns True when a rotation happened.
    """
    try:
        size = log_path.stat().st_size
    except FileNotFoundError:
        return False
    if size < _LOG_MAX_BYTES:
        return False
    _shift_log_backups(log_path)
    if _LOG_BACKUP_COUNT >= 1:
        os.replace(log_path, log_path.with_name(f"{log_path.name}.1"))
    else:
        log_path.unlink(missing_ok=True)
    return True


def _rotate_copytruncate_log_if_needed(log_path: pathlib.Path) -> bool:
    """Copy-truncate rotate a log held open by append-only external writers.

    ``proxy.log`` (uvicorn) and ``watchdog.log`` (start.sh watchdog + runner
    stderr) are written through long-lived ``O_APPEND`` descriptors. Renaming
    the active path would leave those descriptors writing to the rotated
    backup, so this copies complete lines into the newest backup and truncates
    the original inode in place, keeping every append handle valid. A trailing
    partial line suppresses rotation until the writer finishes it so lines are
    never cut. Caller must hold the log's lock.
    """
    try:
        size = log_path.stat().st_size
    except FileNotFoundError:
        return False
    if size < _LOG_MAX_BYTES:
        return False
    try:
        fh = log_path.open("r+b")
    except OSError:
        return False
    with fh:
        fh.seek(0)
        data = fh.read()
        if not data or not data.endswith(b"\n"):
            return False
        backup = log_path.with_name(f"{log_path.name}.1")
        tmp = log_path.with_name(
            f".{log_path.name}.1.{os.getpid()}.{threading.get_ident()}.tmp"
        )
        try:
            if _LOG_BACKUP_COUNT >= 1:
                with tmp.open("wb") as bfh:
                    bfh.write(data)
            # Confirm a complete-line snapshot is stable BEFORE touching backups,
            # so a mid-line append (or write failure) aborts with backups intact.
            stable = False
            for _ in range(3):
                fh.seek(0)
                latest = fh.read()
                if not latest or not latest.endswith(b"\n"):
                    return False
                if latest == data:
                    stable = True
                    break
                if not latest.startswith(data):
                    return False
                if _LOG_BACKUP_COUNT >= 1:
                    with tmp.open("ab") as bfh:
                        bfh.write(latest[len(data):])
                data = latest
            if not stable:
                return False
            _shift_log_backups(log_path)
            if _LOG_BACKUP_COUNT >= 1:
                os.replace(tmp, backup)
            fh.seek(0)
            fh.truncate(0)
        finally:
            tmp.unlink(missing_ok=True)
    return True


def _log_lock_path(log_path: pathlib.Path) -> pathlib.Path:
    return log_path.with_name(f"{log_path.name}.lock")


def _rotate_log_locked(log_path: pathlib.Path, *, copytruncate: bool) -> bool:
    """Rotate one log under its per-file cross-process ``flock``."""
    lock_path = _log_lock_path(log_path)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        lock_fh = lock_path.open("a+", encoding="utf-8")
    except OSError:
        return False
    with lock_fh:
        fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
        try:
            if copytruncate:
                return _rotate_copytruncate_log_if_needed(log_path)
            return _rotate_log_if_needed(log_path)
        except OSError:
            return False
        finally:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def rotate_core_logs(logs_dir: pathlib.Path | None = None) -> int:
    """Rotate any oversized core logs (runner.log, proxy.log, watchdog.log).

    ``runner.log`` is rename-rotated (writers reopen it under the shared lock);
    ``proxy.log`` and ``watchdog.log`` are copy-truncated in place so their
    long-lived append handles (uvicorn / start.sh watchdog) keep writing to the
    active path. Returns the number of logs rotated.
    """
    target_dir = LOGS_DIR if logs_dir is None else logs_dir
    rotated = 0
    with _LOGGER_LOCK:
        for name in _CORE_LOG_PREFIXES:
            log_path = target_dir / name
            if not log_path.exists():
                continue
            if _rotate_log_locked(
                log_path, copytruncate=name in _EXTERNAL_CORE_LOG_NAMES
            ):
                rotated += 1
    return rotated


def _maybe_rotate_aux_logs() -> int:
    """Rotate oversized externally written core logs when runner logs."""
    rotated = 0
    with _LOGGER_LOCK:
        for name in _EXTERNAL_CORE_LOG_NAMES:
            log_path = LOGS_DIR / name
            try:
                if log_path.stat().st_size < _LOG_MAX_BYTES:
                    continue
            except OSError:
                continue
            if _rotate_log_locked(log_path, copytruncate=True):
                rotated += 1
        return rotated


def _append_log_line(line: str) -> None:
    """Append one log line with cross-process locking and size-based rotation."""
    with _LOGGER_LOCK:
        if not LOGS_DIR.is_dir():
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
        log_path = LOGS_DIR / "runner.log"
        lock_path = _log_lock_path(log_path)
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                _rotate_log_if_needed(log_path)
                with log_path.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def log(msg: str) -> None:
    line = f"[{now_iso()}] {msg}"
    with _LOGGER_LOCK:
        if os.environ.get("AO_NO_STDOUT_LOG") != "1":
            print(line, flush=True)
        _append_log_line(line)
        _maybe_rotate_aux_logs()


def prune_old_logs(logs_dir: pathlib.Path, retention_days: int = 14) -> int:
    """Remove per-step logs and patch files older than retention_days.

    Preserves core logs (runner.log*, proxy.log*, watchdog.log*).
    """
    if retention_days <= 0 or not logs_dir.is_dir():
        return 0
    cutoff = time.time() - (retention_days * 86400)
    removed = 0
    for entry in logs_dir.iterdir():
        if not entry.is_file():
            continue
        if entry.name.startswith(_CORE_LOG_PREFIXES):
            continue
        if entry.suffix not in {".log", ".patch"}:
            continue
        try:
            if entry.stat().st_mtime < cutoff:
                entry.unlink()
                removed += 1
        except OSError:
            continue
    return removed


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
    payload = json.dumps(data, indent=2) + "\n"
    tmp_path: pathlib.Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=path.parent,
            prefix=path.name + ".",
            suffix=".tmp",
            delete=False,
        ) as tmp:
            tmp_path = pathlib.Path(tmp.name)
            tmp.write(payload)
            tmp.flush()
        os.replace(tmp_path, path)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


@contextlib.contextmanager
def state_lock() -> Iterator[None]:
    """Serialize read-modify-write access to state/state.json across runner.py and discover.py.

    Lock ordering: acquire state_lock before queue_lock; never acquire
    state_lock while holding queue_lock.
    """
    STATE_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with STATE_LOCK_PATH.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


_HISTORY_LOCK = threading.Lock()
_HISTORY_OUTCOMES = ("done", "blocked", "retry_later")


def append_run_history(entry: dict[str, Any], path: pathlib.Path | None = None) -> None:
    """Append one compact JSON line to the run history file under an exclusive lock."""
    target = path if path is not None else HISTORY_PATH
    target.parent.mkdir(parents=True, exist_ok=True)
    lock_path = target.with_name(target.name + ".lock")
    line = json.dumps(entry, separators=(",", ":"))
    with _HISTORY_LOCK:
        with lock_path.open("a+", encoding="utf-8") as lock_fh:
            fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX)
            try:
                with target.open("a", encoding="utf-8") as fh:
                    fh.write(line + "\n")
                    fh.flush()
            finally:
                fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)


def _history_number(value: Any) -> float:
    if isinstance(value, bool):
        return 0.0
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _finalize_history_bucket(rows: list[dict[str, Any]]) -> dict[str, Any]:
    bucket: dict[str, Any] = {
        "done": 0,
        "blocked": 0,
        "retry_later": 0,
        "avg_rounds": 0.0,
        "avg_duration_sec": 0.0,
        "first_pass_approval_rate": 0.0,
    }
    if not rows:
        return bucket
    rounds_total = 0.0
    duration_total = 0.0
    for entry in rows:
        outcome = entry.get("outcome")
        if outcome in _HISTORY_OUTCOMES:
            bucket[outcome] += 1
        rounds_total += _history_number(entry.get("rounds"))
        duration_total += _history_number(entry.get("duration_sec"))
    count = len(rows)
    bucket["avg_rounds"] = rounds_total / count
    bucket["avg_duration_sec"] = duration_total / count
    done_count = bucket["done"]
    if done_count:
        first_pass = sum(
            1
            for entry in rows
            if entry.get("outcome") == "done" and _history_number(entry.get("rounds")) == 1
        )
        bucket["first_pass_approval_rate"] = first_pass / done_count
    return bucket


def summarize_history(path: pathlib.Path | None = None) -> dict[str, Any]:
    """Summarize state/history.jsonl, skipping blank/malformed lines."""
    target = path if path is not None else HISTORY_PATH
    records: list[dict[str, Any]] = []
    projects: dict[str, list[dict[str, Any]]] = {}
    try:
        fh = target.open("r", encoding="utf-8", errors="replace")
    except OSError:
        fh = None
    if fh is not None:
        with fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    entry = json.loads(line)
                except (json.JSONDecodeError, ValueError):
                    continue
                if not isinstance(entry, dict):
                    continue
                if entry.get("outcome") not in _HISTORY_OUTCOMES:
                    continue
                records.append(entry)
                project = str(entry.get("project") or "unknown")
                projects.setdefault(project, []).append(entry)
    return {
        "overall": _finalize_history_bucket(records),
        "projects": {
            name: _finalize_history_bucket(rows) for name, rows in sorted(projects.items())
        },
    }


def format_history_summary(summary: dict[str, Any]) -> str:
    def _line(label: str, data: dict[str, Any]) -> str:
        return (
            f"{label}: done={data.get('done', 0)} blocked={data.get('blocked', 0)} "
            f"retry_later={data.get('retry_later', 0)} "
            f"avg_rounds={float(data.get('avg_rounds', 0.0) or 0.0):.2f} "
            f"avg_duration_sec={float(data.get('avg_duration_sec', 0.0) or 0.0):.2f} "
            f"first_pass_approval_rate={float(data.get('first_pass_approval_rate', 0.0) or 0.0):.2f}"
        )

    lines = ["Run history summary", _line("Overall", summary.get("overall", {}))]
    projects = summary.get("projects", {})
    if not projects:
        lines.append("No recorded task runs.")
    for name, data in projects.items():
        lines.append(_line(f"  {name}", data))
    return "\n".join(lines)


def _queue_thread_lock(qpath: pathlib.Path) -> threading.Lock:
    """Return the in-process lock for one queue path (pair with queue_lock's flock)."""
    key = str(pathlib.Path(qpath).resolve())
    with _QUEUE_THREAD_LOCKS_GUARD:
        lock = _QUEUE_THREAD_LOCKS.get(key)
        if lock is None:
            lock = threading.Lock()
            _QUEUE_THREAD_LOCKS[key] = lock
        return lock


@contextlib.contextmanager
def queue_lock(qpath: pathlib.Path) -> Iterator[None]:
    """Serialize read-modify-write access to a queue file across threads/processes.

    Acquires the in-process per-queue thread lock and an exclusive ``flock`` on
    the matching ``<queue>.lock`` file (shared with discover.py and cleanup.sh).
    Not reentrant: never call queue_lock while already holding the same queue's
    lock.

    Lock ordering (deadlock-free): when both are required, acquire state_lock()
    before queue_lock(). Never acquire state_lock() while holding queue_lock(),
    and never acquire queue_lock() while holding _STATE_MEM_LOCK (snapshot state
    fields under _STATE_MEM_LOCK before entering this context).
    """
    with _queue_thread_lock(qpath):
        lock_path = qpath.with_name(qpath.name + ".lock")
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with lock_path.open("a+", encoding="utf-8") as fh:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _parse_total_calls(entry: Any) -> int:
    if not isinstance(entry, dict):
        return 0
    try:
        return int(entry.get("total_calls", 0) or 0)
    except (TypeError, ValueError):
        return 0


def _merge_cooldown_map(state: dict[str, Any], latest: dict[str, Any], field: str) -> None:
    disk_cd = latest.get(field)
    if not isinstance(disk_cd, dict):
        return
    mem_cd = state.get(field)
    if not isinstance(mem_cd, dict):
        mem_cd = {}
    now_ts = time.time()
    cleaned_cd: dict[str, float] = {}
    for model_k, until_v in mem_cd.items():
        try:
            val = float(until_v or 0)
        except (TypeError, ValueError):
            continue
        if val > now_ts:
            cleaned_cd[model_k] = val
    for model_k, until_v in disk_cd.items():
        try:
            val = float(until_v or 0)
        except (TypeError, ValueError):
            continue
        if val > now_ts:
            cleaned_cd[model_k] = max(cleaned_cd.get(model_k, 0.0), val)
    state[field] = cleaned_cd


def _merge_shared_state(state: dict[str, Any], latest: Any) -> None:
    """Merge disk-owned daily_usage/cooldowns into in-memory state safely."""
    if not isinstance(latest, dict):
        return
    disk_daily = latest.get("daily_usage")
    if isinstance(disk_daily, dict):
        mem_daily = state.get("daily_usage")
        if not isinstance(mem_daily, dict):
            mem_daily = {}
            state["daily_usage"] = mem_daily
        for day_k, day_v in disk_daily.items():
            if not isinstance(day_v, dict):
                continue
            cur = mem_daily.get(day_k)
            if not isinstance(cur, dict) or _parse_total_calls(day_v) > _parse_total_calls(cur):
                mem_daily[day_k] = day_v
    _merge_cooldown_map(state, latest, "model_cooldowns")
    _merge_cooldown_map(state, latest, "model_quota_cooldowns")


_PROGRESS_BASELINE_KEY = "_progress_baseline"


def _progress_entry_key(entry: Any) -> str:
    """Stable identity key for one completed/blocked progress entry."""
    if isinstance(entry, dict) and entry.get("task_id") is not None:
        return "id:" + str(entry.get("task_id"))
    try:
        return "raw:" + json.dumps(entry, sort_keys=True, separators=(",", ":"), default=str)
    except (TypeError, ValueError):
        return "raw:" + repr(entry)


def _snapshot_progress(pstate: Any) -> dict[str, list[Any]]:
    if not isinstance(pstate, dict):
        return {"completed": [], "blocked": []}
    completed = pstate.get("completed")
    blocked = pstate.get("blocked")
    return {
        "completed": list(completed) if isinstance(completed, list) else [],
        "blocked": list(blocked) if isinstance(blocked, list) else [],
    }


def _progress_baseline(state: dict[str, Any]) -> dict[str, Any]:
    baseline = state.get(_PROGRESS_BASELINE_KEY)
    if not isinstance(baseline, dict):
        baseline = {}
        state[_PROGRESS_BASELINE_KEY] = baseline
    return baseline


def seed_state_progress_baseline(state: dict[str, Any]) -> None:
    """Record currently-known progress as the merge baseline for freshly loaded state."""
    with _STATE_MEM_LOCK:
        baseline = _progress_baseline(state)
        projects = state.get("projects")
        if isinstance(projects, dict):
            for name, pstate in projects.items():
                if name not in baseline:
                    baseline[name] = _snapshot_progress(pstate)


def _merge_progress_list(base: Any, mem: Any, disk: Any) -> list[Any]:
    """Three-way merge completed/blocked lists (base=last synced, mem=local, disk=external).

    Local additions are kept, external additions are kept, and external removals
    (for example an external ``--requeue`` deleting a blocked entry) are preserved
    unless the local side explicitly removed the entry too.
    """
    base_list = base if isinstance(base, list) else []
    mem_list = mem if isinstance(mem, list) else []
    disk_list = disk if isinstance(disk, list) else []
    base_keys = {_progress_entry_key(e) for e in base_list}
    mem_keys = {_progress_entry_key(e) for e in mem_list}
    removed = base_keys - mem_keys
    added = mem_keys - base_keys
    merged: list[Any] = []
    present: set[str] = set()
    for entry in disk_list:
        key = _progress_entry_key(entry)
        if key in removed:
            continue
        merged.append(entry)
        present.add(key)
    for entry in mem_list:
        key = _progress_entry_key(entry)
        if key in added and key not in present:
            merged.append(entry)
            present.add(key)
    return merged


def _merge_project_progress(
    state: dict[str, Any], latest: Any, project_name: str | None = None
) -> None:
    """Refresh disk-owned completed/blocked lists for externally edited projects.

    Requeue and other CLI tools update state on disk while a runner process may
    still hold an older in-memory snapshot. Only the progress lists are refreshed
    here so in-memory fields (active_task, status, idle cache) stay intact.
    """
    if not isinstance(latest, dict):
        return
    disk_projects = latest.get("projects")
    mem_projects = state.get("projects")
    if not isinstance(disk_projects, dict) or not isinstance(mem_projects, dict):
        return
    baseline = _progress_baseline(state)
    targets = [project_name] if project_name is not None else list(disk_projects.keys())
    for name in targets:
        disk_pstate = disk_projects.get(name)
        mem_pstate = mem_projects.get(name)
        if name is None or not isinstance(disk_pstate, dict) or not isinstance(mem_pstate, dict):
            continue
        for key in ("completed", "blocked"):
            disk_list = disk_pstate.get(key)
            if isinstance(disk_list, list):
                mem_pstate[key] = list(disk_list)
        baseline[name] = _snapshot_progress(mem_pstate)


def sync_shared_state_from_disk(state: dict[str, Any], project_name: str | None = None) -> None:
    """Refresh shared counters/cooldowns plus external project progress from disk."""
    if not STATE_PATH.exists():
        return
    try:
        latest = load_json(STATE_PATH, {})
    except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return
    with _STATE_MEM_LOCK:
        _merge_shared_state(state, latest)
        _merge_project_progress(state, latest, project_name)


def _merge_projects_for_save(
    mem_projects: Any,
    disk_projects: Any,
    project_name: str | None = None,
    baseline: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Merge projects so saving cannot clobber disk progress or other projects."""
    merged: dict[str, Any] = dict(disk_projects) if isinstance(disk_projects, dict) else {}
    if isinstance(mem_projects, dict):
        if project_name is None:
            targets = list(mem_projects.items())
        else:
            targets = (
                [(project_name, mem_projects[project_name])]
                if project_name in mem_projects
                else []
            )
        for name, pstate in targets:
            if not isinstance(pstate, dict):
                if name not in merged:
                    merged[name] = pstate
                continue
            disk_pstate = merged.get(name)
            if isinstance(disk_pstate, dict):
                has_base = isinstance(baseline, dict) and name in baseline
                base_pstate = baseline.get(name) if isinstance(baseline, dict) else None
                base_dict = base_pstate if isinstance(base_pstate, dict) else {}
                for key in ("completed", "blocked"):
                    mem_list = pstate.get(key) if isinstance(pstate.get(key), list) else []
                    disk_list = disk_pstate.get(key) if isinstance(disk_pstate.get(key), list) else []
                    if has_base:
                        merged_list = _merge_progress_list(
                            base_dict.get(key), mem_list, disk_list
                        )
                    else:
                        # No baseline yet (state not seeded from disk): keep the
                        # legacy behavior of saving the local progress list as-is.
                        merged_list = list(mem_list)
                    pstate[key] = merged_list
            merged[name] = pstate
    return merged


def save_state(state: dict[str, Any], project_name: str | None = None) -> None:
    """Atomically save state preserving concurrent usage plus external progress edits.

    Completed/blocked lists are merged three-way (last synced baseline, in-memory
    state, disk) under state_lock so an external ``--requeue`` during an active
    cycle is not resurrected by the runner's next save.
    """
    with _STATE_MEM_LOCK:
        with state_lock():
            latest: Any = {}
            if STATE_PATH.exists():
                try:
                    latest = load_json(STATE_PATH, {})
                except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError):
                    latest = {}
            if isinstance(latest, dict):
                _merge_shared_state(state, latest)
            disk_projects = latest.get("projects") if isinstance(latest, dict) else None
            baseline = _progress_baseline(state)
            mem_projects = state.get("projects")
            if project_name is None:
                target_names = list(mem_projects.keys()) if isinstance(mem_projects, dict) else []
            else:
                target_names = [project_name]
            payload = dict(state)
            payload.pop(_PROGRESS_BASELINE_KEY, None)
            payload.pop(_PROXY_MODEL_COOLDOWNS_KEY, None)
            payload["projects"] = _merge_projects_for_save(
                mem_projects, disk_projects, project_name, baseline
            )
            save_json_atomic(STATE_PATH, payload)
            saved_projects = payload.get("projects")
            if isinstance(saved_projects, dict):
                for name in target_names:
                    if name in saved_projects:
                        baseline[name] = _snapshot_progress(saved_projects[name])


def _get_project_state(state: dict[str, Any], name: str) -> dict[str, Any]:
    default = {"completed": [], "blocked": [], "last_run": None, "last_status": "idle"}
    with _STATE_MEM_LOCK:
        projects = state.setdefault("projects", {})
        if not isinstance(projects, dict):
            projects = {}
            state["projects"] = projects
        pstate = projects.setdefault(name, dict(default))
        if not isinstance(pstate, dict):
            pstate = dict(default)
            projects[name] = pstate
        pstate.setdefault("completed", [])
        pstate.setdefault("blocked", [])
        return pstate


def _record_skip_status(pstate: dict[str, Any], name: str, status: str) -> bool:
    """Record a skip status in memory under state + skip-log locks.

    Returns True when the persisted/logged status changed so callers can save/log once.
    """
    with _STATE_MEM_LOCK:
        with _LAST_LOGGED_SKIP_LOCK:
            if pstate.get("last_status") == status and _LAST_LOGGED_SKIP.get(name) == status:
                return False
            pstate["last_status"] = status
            pstate["last_run"] = now_iso()
            _LAST_LOGGED_SKIP[name] = status
            return True


def disk_free_percent(path: pathlib.Path) -> float:
    target = path if path.exists() else path.parent
    usage = shutil.disk_usage(target)
    if usage.total <= 0:
        return 100.0
    return (usage.free / usage.total) * 100.0


class BatteryStatus(NamedTuple):
    """Battery/power snapshot: power source, charge percent, and charging state."""

    on_battery: bool | None
    percent: int | None = None
    charging: bool | None = None


_PMSET_PERCENT_RE = re.compile(r"(\d{1,3}(?:\.\d+)?)\s*%")


def _clamp_battery_percent(value: float | int | None) -> int | None:
    if value is None:
        return None
    try:
        pct = float(value)
    except (TypeError, ValueError):
        return None
    if pct != pct:  # NaN
        return None
    return int(max(0, min(100, round(pct))))


def parse_pmset_battery(output: str) -> BatteryStatus:
    """Parse macOS ``pmset -g batt`` output into a :class:`BatteryStatus`."""
    text = output or ""
    percent: int | None = None
    match = _PMSET_PERCENT_RE.search(text)
    if match:
        try:
            percent = _clamp_battery_percent(float(match.group(1)))
        except ValueError:
            percent = None
    lower = text.lower()
    charging = False
    if re.search(r"\bdischarging\b", lower) or re.search(r"\bnot charging\b", lower):
        charging = False
    elif re.search(r"\bcharging\b", lower):
        charging = True
    if "battery power" in lower:
        return BatteryStatus(True, percent, charging)
    if "ac power" in lower:
        return BatteryStatus(False, percent, charging)
    if re.search(r"\bdischarging\b", lower):
        return BatteryStatus(True, percent, False)
    if charging:
        return BatteryStatus(False, percent, True)
    if re.search(r"\bcharged\b", lower):
        return BatteryStatus(False, percent, False)
    return BatteryStatus(None, percent, None)


def _read_battery_percent(dev: pathlib.Path) -> int | None:
    cap_file = dev / "capacity"
    if cap_file.is_file():
        try:
            raw = cap_file.read_text(encoding="utf-8", errors="ignore").strip()
            if raw:
                return _clamp_battery_percent(float(raw))
        except (OSError, ValueError):
            pass
    for now_name, full_name in (
        ("energy_now", "energy_full"),
        ("charge_now", "charge_full"),
    ):
        now_file = dev / now_name
        full_file = dev / full_name
        if not (now_file.is_file() and full_file.is_file()):
            continue
        try:
            now = float(now_file.read_text(encoding="utf-8", errors="ignore").strip())
            full = float(full_file.read_text(encoding="utf-8", errors="ignore").strip())
        except (OSError, ValueError):
            continue
        if full > 0:
            return _clamp_battery_percent((now / full) * 100.0)
    return None


def _linux_power_supply_status(ps_dir: pathlib.Path) -> BatteryStatus:
    """Inspect Linux sysfs power_supply entries; returns None fields when undetermined."""
    if not ps_dir.is_dir():
        return BatteryStatus(None, None, None)
    saw_battery = False
    external_online = False
    battery_charging = False
    battery_charging_state = False
    percents: list[int] = []
    for dev in sorted(ps_dir.iterdir()):
        dtype = dev / "type"
        if not dtype.is_file():
            continue
        try:
            kind = dtype.read_text(encoding="utf-8", errors="ignore").strip()
            if kind == "Battery":
                saw_battery = True
                status_file = dev / "status"
                if status_file.is_file():
                    status = status_file.read_text(encoding="utf-8", errors="ignore").strip().lower()
                    if status in {"charging", "full"}:
                        battery_charging = True
                    if status == "charging":
                        battery_charging_state = True
                pct = _read_battery_percent(dev)
                if pct is not None:
                    percents.append(pct)
            else:
                online_file = dev / "online"
                if online_file.is_file() and online_file.read_text(encoding="utf-8", errors="ignore").strip() == "1":
                    external_online = True
        except OSError:
            continue
    percent = int(round(sum(percents) / len(percents))) if percents else None
    charging: bool | None = battery_charging_state if saw_battery else None
    if external_online or battery_charging:
        return BatteryStatus(False, percent, charging)
    if saw_battery:
        return BatteryStatus(True, percent, charging)
    return BatteryStatus(None, percent, charging)


def _linux_power_supply_on_battery(ps_dir: pathlib.Path) -> bool | None:
    """Inspect Linux sysfs power_supply entries; returns None when undetermined."""
    return _linux_power_supply_status(ps_dir).on_battery


def battery_status() -> BatteryStatus:
    """Return battery/power status, with ``None`` fields when detection is unavailable."""
    try:
        if sys.platform == "darwin" and shutil.which("pmset"):
            r = subprocess.run(["pmset", "-g", "batt"], capture_output=True, text=True, timeout=5)
            if r.returncode == 0:
                return parse_pmset_battery(r.stdout)
        elif sys.platform.startswith("linux"):
            return _linux_power_supply_status(pathlib.Path("/sys/class/power_supply"))
    except (OSError, subprocess.SubprocessError):
        return BatteryStatus(None, None, None)
    return BatteryStatus(None, None, None)


def is_on_battery() -> bool | None:
    """Return True if running on battery power, False on AC, or None if unknown."""
    return battery_status().on_battery


def resolve_battery_guard_config(cfg: dict[str, Any]) -> tuple[bool, float]:
    """Resolve ``(enabled, threshold_pct)`` for the battery pre-flight guard.

    ``pause_on_battery`` is the master switch (legacy default ``false``): when
    false/unset it disables the guard even if ``pause_on_battery_pct`` is set.
    When enabled, ``pause_on_battery_pct`` defaults to 20 and is clamped to
    0..100; thresholds ``<= 0`` preserve legacy pause-on-any-battery behavior.
    """
    if not _cfg_bool(cfg, "pause_on_battery", False):
        return False, 0.0
    raw = cfg.get("pause_on_battery_pct")
    if raw is None or raw == "":
        threshold = DEFAULT_PAUSE_ON_BATTERY_PCT
    else:
        try:
            threshold = float(raw)
        except (TypeError, ValueError):
            threshold = DEFAULT_PAUSE_ON_BATTERY_PCT
    if threshold != threshold:  # NaN
        threshold = DEFAULT_PAUSE_ON_BATTERY_PCT
    return True, max(0.0, min(100.0, threshold))


def guard_reason_key(reason: str) -> str:
    """Normalize guard reason details (e.g. fluctuating disk %) for log deduplication."""
    return reason.split(":", 1)[0]


def check_preflight_guards(
    cfg: dict[str, Any],
    state: dict[str, Any],
    check_path: pathlib.Path | list[pathlib.Path],
) -> tuple[bool, str]:
    """Check hardware and budget guards before running tasks.

    Returns (ok_to_run, reason_if_paused).
    """
    paths = [check_path] if isinstance(check_path, (str, pathlib.Path)) else list(check_path)
    try:
        min_free_pct = float(cfg.get("min_free_disk_pct", 15) or 0)
    except (TypeError, ValueError):
        min_free_pct = 15.0
    if min_free_pct > 0:
        for path in paths:
            try:
                free_pct = disk_free_percent(pathlib.Path(path))
            except OSError:
                continue
            if free_pct < min_free_pct:
                return False, f"low_disk:{free_pct:.1f}%<{min_free_pct:.1f}%"

    battery_guard_enabled, pause_below_pct = resolve_battery_guard_config(cfg)
    if battery_guard_enabled:
        battery = battery_status()
        if battery.on_battery is True and battery.charging is not True:
            if pause_below_pct <= 0 or battery.percent is None:
                # Legacy/explicit pause-any-battery or unknown charge level.
                return False, "on_battery"
            if battery.percent < pause_below_pct:
                return False, f"on_battery:{battery.percent}%<{pause_below_pct:g}%"

    try:
        max_calls = int(cfg.get("max_calls_per_day", 0) or 0)
    except (TypeError, ValueError):
        max_calls = 0
    if max_calls > 0:
        with _STATE_MEM_LOCK:
            daily = state.get("daily_usage")
            day = daily.get(today_str(), {}) if isinstance(daily, dict) else {}
        try:
            used = int(day.get("total_calls", 0) or 0) if isinstance(day, dict) else 0
        except (TypeError, ValueError):
            used = 0
        if used >= max_calls:
            return False, f"daily_call_cap:{used}/{max_calls}"

    return True, ""


def check_proxy_health(proxy_url: str, timeout: float = 5.0) -> dict[str, Any] | None:
    try:
        with urllib.request.urlopen(
            f"{proxy_url.rstrip('/')}/health", timeout=timeout
        ) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            return data if isinstance(data, dict) else None
    except (urllib.error.URLError, TimeoutError, OSError, ValueError, http.client.HTTPException):
        return None


def _reset_proxy_health_cache() -> None:
    """Clear the cached /health snapshots (used by tests and after config reloads)."""
    with _PROXY_HEALTH_CACHE_LOCK:
        _PROXY_HEALTH_CACHE.clear()


def _fetch_proxy_health_cached(
    proxy_url: str, cfg: dict[str, Any]
) -> tuple[dict[str, Any] | None, float]:
    """Return (health_or_None, cache_age_sec) using a short shared cache.

    The cache key includes the current ``check_proxy_health`` callable identity so
    replacing it (for example with a test double) never serves stale entries.
    Failed fetches are cached for the same short TTL to avoid paying the timeout
    on every worker invocation when the proxy is unavailable.
    """
    url_key = str(proxy_url or DEFAULT_PROXY_URL).rstrip("/")
    ttl = max(0.0, _cfg_float(cfg, "proxy_health_cache_sec", DEFAULT_PROXY_HEALTH_CACHE_SEC))
    timeout = max(
        0.05, _cfg_float(cfg, "proxy_health_timeout_sec", DEFAULT_PROXY_HEALTH_TIMEOUT_SEC)
    )
    fetcher = check_proxy_health
    now_mono = time.monotonic()
    with _PROXY_HEALTH_CACHE_LOCK:
        entry = _PROXY_HEALTH_CACHE.get(url_key)
        if ttl > 0 and entry is not None and entry.get("fetcher") is fetcher:
            age = max(0.0, now_mono - float(entry.get("fetched_mono") or now_mono))
            if age < ttl:
                cached = entry.get("health")
                return (cached if isinstance(cached, dict) else None), age
        try:
            health = fetcher(proxy_url, timeout=timeout)
        except TypeError:
            try:
                health = fetcher(proxy_url)
            except Exception:
                health = None
        except Exception:
            health = None
        if not isinstance(health, dict):
            health = None
        _PROXY_HEALTH_CACHE[url_key] = {
            "fetcher": fetcher,
            "health": health,
            "fetched_mono": now_mono,
        }
        return health, 0.0


def wait_for_proxy(proxy_url: str, max_wait_sec: int = 30) -> bool:
    deadline = time.monotonic() + max_wait_sec
    while time.monotonic() < deadline:
        if check_proxy_health(proxy_url):
            return True
        time.sleep(2)
    return False


def _decode_process_output(data: Any) -> str:
    if data is None:
        return ""
    if isinstance(data, bytes):
        return data.decode("utf-8", errors="replace")
    return str(data)


def _terminate_process_group(
    proc: subprocess.Popen[Any], grace_sec: float = _PROCESS_GROUP_TERM_GRACE_SEC
) -> None:
    """Terminate a process and its whole process group (best-effort SIGTERM then SIGKILL)."""
    if proc is None:
        return
    pgid = proc.pid
    try:
        os.killpg(pgid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    deadline = time.monotonic() + max(0.0, float(grace_sec))
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.02)
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass
    try:
        os.killpg(pgid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        pass
    try:
        proc.wait(timeout=1.0)
    except subprocess.TimeoutExpired:
        pass


def _drain_nonblocking(
    streams: dict[int, str],
    out_bytes: bytearray,
    err_bytes: bytearray,
) -> None:
    """Read all currently-available bytes from non-blocking pipe fds."""
    for fd in list(streams.keys()):
        while True:
            try:
                chunk = os.read(fd, 65536)
            except BlockingIOError:
                break
            except OSError:
                chunk = b""
            if not chunk:
                streams.pop(fd, None)
                break
            if streams[fd] == "stdout":
                out_bytes.extend(chunk)
            else:
                err_bytes.extend(chunk)
            if len(chunk) < 65536:
                break


def _run_cmd_with_early_abort(
    cmd: list[str] | str,
    cwd: pathlib.Path,
    timeout: int,
    shell: bool,
    early_abort: Any,
) -> subprocess.CompletedProcess[str]:
    """Run a command in its own process group, streaming output for early abort.

    When ``early_abort(combined_output)`` returns True the process group is
    terminated and a CompletedProcess with ``early_aborted=True`` is returned.
    Raises ``subprocess.TimeoutExpired`` (with partial output attached) on timeout.
    """
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        shell=shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    streams: dict[int, str] = {}
    for kind, pipe in (("stdout", proc.stdout), ("stderr", proc.stderr)):
        if pipe is None:
            continue
        fd = pipe.fileno()
        os.set_blocking(fd, False)
        streams[fd] = kind
    out_bytes = bytearray()
    err_bytes = bytearray()
    deadline = time.monotonic() + max(0.0, float(timeout))
    timed_out = False
    aborted = False
    try:
        while True:
            fds = list(streams.keys())
            if fds:
                try:
                    ready, _, _ = select.select(fds, [], [], _EARLY_ABORT_POLL_SEC)
                except OSError:
                    ready = []
                if ready:
                    _drain_nonblocking(streams, out_bytes, err_bytes)
            else:
                time.sleep(0.02)
            if early_abort is not None:
                combined = (
                    out_bytes.decode("utf-8", errors="replace")
                    + "\n"
                    + err_bytes.decode("utf-8", errors="replace")
                )
                if early_abort(combined):
                    aborted = True
                    break
            if time.monotonic() >= deadline:
                timed_out = True
                break
            if proc.poll() is not None:
                _drain_nonblocking(streams, out_bytes, err_bytes)
                break
    finally:
        if timed_out or aborted:
            _terminate_process_group(proc)
            _drain_nonblocking(streams, out_bytes, err_bytes)
        for pipe in (proc.stdout, proc.stderr):
            if pipe is not None:
                try:
                    pipe.close()
                except OSError:
                    pass
    out_text = out_bytes.decode("utf-8", errors="replace")
    err_text = err_bytes.decode("utf-8", errors="replace")
    if timed_out:
        raise subprocess.TimeoutExpired(cmd, timeout, output=out_text, stderr=err_text)
    rc = proc.poll()
    if rc is None:
        rc = -signal.SIGTERM
    result = subprocess.CompletedProcess(cmd, rc, out_text, err_text)
    if aborted:
        result.early_aborted = True  # type: ignore[attr-defined]
    return result


def run_cmd(
    cmd: list[str] | str,
    cwd: pathlib.Path,
    timeout: int,
    shell: bool = False,
    *,
    early_abort: Any = None,
) -> subprocess.CompletedProcess[str]:
    """Run a command in its own process group, killing the whole group on timeout."""
    if early_abort is not None:
        return _run_cmd_with_early_abort(cmd, cwd, timeout, shell, early_abort)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        shell=shell,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        start_new_session=True,
    )
    try:
        out_b, err_b = proc.communicate(timeout=timeout)
    except subprocess.TimeoutExpired:
        _terminate_process_group(proc)
        try:
            out_b, err_b = proc.communicate(timeout=1.0)
        except subprocess.TimeoutExpired:
            out_b, err_b = b"", b""
        raise subprocess.TimeoutExpired(
            cmd,
            timeout,
            output=_decode_process_output(out_b),
            stderr=_decode_process_output(err_b),
        )
    return subprocess.CompletedProcess(
        cmd,
        proc.returncode,
        _decode_process_output(out_b),
        _decode_process_output(err_b),
    )


def _cfg_bool(cfg: dict[str, Any], key: str, default: bool = False) -> bool:
    value = cfg.get(key, default) if isinstance(cfg, dict) else default
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        return value.strip().lower() in {"1", "true", "yes", "on"}
    return bool(value)


def _resolve_opt_int(value: Any, default: int) -> int:
    try:
        return default if value is None else int(value)
    except (TypeError, ValueError):
        return default


def resolve_pr_ci_config(plan: dict[str, Any], proj: dict[str, Any], cfg: dict[str, Any]) -> dict[str, Any]:
    """Resolve PR/CI options with task > project > global precedence."""
    sources = (plan, proj, cfg)

    def pick_bool(key: str, default: bool) -> bool:
        for source in sources:
            if isinstance(source, dict) and source.get(key) is not None:
                return _cfg_bool(source, key, default)
        return default

    def pick_int(key: str, default: int) -> int:
        for source in sources:
            if isinstance(source, dict) and source.get(key) is not None:
                return _resolve_opt_int(source.get(key), default)
        return default

    return {
        "open_pr": pick_bool("open_pr", False),
        "wait_for_ci": pick_bool("wait_for_ci", False),
        "ci_timeout_sec": max(0, pick_int("ci_timeout_sec", 900)),
        "ci_poll_sec": max(1, pick_int("ci_poll_sec", 30)),
    }


def _coerce_timeout_sec(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return max(1, int(value))
    except (TypeError, ValueError):
        return None


def resolve_role_timeout_sec(
    cfg: dict[str, Any],
    role: str | None,
    proj: dict[str, Any] | None = None,
) -> int:
    """Resolve the per-invocation model timeout for a role (clamped >= 1s).

    Precedence: project <role>_timeout_sec -> global <role>_timeout_sec ->
    project opencode_timeout_sec -> global opencode_timeout_sec -> documented
    per-role default (coder 900s, reviewer/orchestrator 300s), else
    DEFAULT_OPENCODE_TIMEOUT_SEC (1800s).
    """
    role_norm = (role or "").strip().lower() or None
    if role_norm:
        for source in (proj, cfg):
            if isinstance(source, dict):
                value = _coerce_timeout_sec(source.get(f"{role_norm}_timeout_sec"))
                if value is not None:
                    return value
    for source in (proj, cfg):
        if isinstance(source, dict):
            value = _coerce_timeout_sec(source.get("opencode_timeout_sec"))
            if value is not None:
                return value
    if role_norm in DEFAULT_ROLE_TIMEOUT_SEC:
        return DEFAULT_ROLE_TIMEOUT_SEC[role_norm]
    return DEFAULT_OPENCODE_TIMEOUT_SEC


def resolve_git_guard_timeout(plan: dict[str, Any], proj: dict[str, Any], cfg: dict[str, Any]) -> int:
    """Resolve the git-guard subprocess timeout (task > project > global), clamped >= 1s."""
    for source in (plan, proj, cfg):
        if isinstance(source, dict) and source.get("git_guard_timeout_sec") is not None:
            value = _resolve_opt_int(source.get("git_guard_timeout_sec"), GIT_GUARD_DEFAULT_TIMEOUT_SEC)
            return max(1, value)
    return GIT_GUARD_DEFAULT_TIMEOUT_SEC


def resolve_push_retry_config(
    plan: dict[str, Any], proj: dict[str, Any], cfg: dict[str, Any]
) -> dict[str, int]:
    """Resolve push-pending retry limits with task > project > global precedence."""
    sources = (plan, proj, cfg)

    def pick_int(key: str, default: int) -> int:
        for source in sources:
            if isinstance(source, dict) and source.get(key) is not None:
                return _resolve_opt_int(source.get(key), default)
        return default

    max_attempts = max(1, pick_int("push_retry_max_attempts", DEFAULT_PUSH_RETRY_MAX_ATTEMPTS))
    backoff = max(0, pick_int("push_retry_backoff_sec", DEFAULT_PUSH_RETRY_BACKOFF_SEC))
    max_backoff = max(
        backoff, pick_int("push_retry_max_backoff_sec", DEFAULT_PUSH_RETRY_MAX_BACKOFF_SEC)
    )
    return {
        "max_attempts": max_attempts,
        "backoff_sec": backoff,
        "max_backoff_sec": max_backoff,
    }


def strip_ansi(text: str) -> str:
    """Remove ANSI/VT escape sequences from hook/command output."""
    return _ANSI_ESCAPE_RE.sub("", str(text or ""))


def format_git_guard_output(text: str, limit: int = GIT_GUARD_OUTPUT_MAX_CHARS) -> str:
    """Return ANSI-free, trimmed, truncated output suitable for logs and review issues."""
    cleaned = strip_ansi(text).strip()
    if len(cleaned) <= limit:
        return cleaned
    suffix = "... (truncated)"
    return cleaned[: max(0, limit - len(suffix))].rstrip() + suffix


def classify_git_guard_failure(output: str) -> str:
    """Classify a non-zero git-guard exit as 'hard_refusal' or retryable 'hook_failure'."""
    lower = strip_ansi(output).lower()
    if any(marker in lower for marker in _GUARD_HARD_REFUSAL_MARKERS):
        return "hard_refusal"
    return "hook_failure"


def parse_git_guard_result(output: str) -> dict[str, Any]:
    """Parse the optional `[git-guard] RESULT: {...}` structured line from guard output."""
    for line in strip_ansi(output).splitlines():
        stripped = line.strip()
        if not stripped.startswith(_GUARD_RESULT_PREFIX):
            continue
        payload = stripped[len(_GUARD_RESULT_PREFIX):].strip()
        try:
            data = json.loads(payload)
        except (json.JSONDecodeError, ValueError):
            continue
        if isinstance(data, dict):
            return data
    return {}


def git_commit_exists(repo: pathlib.Path, commit: str) -> bool:
    rev = str(commit or "").strip()
    if not rev:
        return False
    r = run_cmd(["git", "cat-file", "-e", f"{rev}^{{commit}}"], repo, 15)
    return r.returncode == 0


def _truncate_detail(text: str, limit: int = 400) -> str:
    cleaned = " ".join(str(text or "").split())
    if len(cleaned) <= limit:
        return cleaned
    return cleaned[: max(0, limit - 3)].rstrip() + "..."


def _gh_auth_error(output: str) -> bool:
    lower = (output or "").lower()
    return any(
        token in lower
        for token in (
            "gh auth login",
            "not logged in",
            "authentication",
            "unauthorized",
            "login required",
            "gh_token",
        )
    )


def ensure_pull_request(
    repo: pathlib.Path,
    head_branch: str,
    base_branch: str,
    title: str,
    body: str,
) -> tuple[bool, str]:
    """Ensure a PR exists for head_branch -> base_branch.

    Returns (ok, pr_url_or_message). Skips cleanly (returning False with a
    message) when gh is missing/unauthenticated or the branch is ineligible.
    """
    head = str(head_branch or "").strip()
    base = str(base_branch or "").strip()
    repo_name = pathlib.Path(repo).name
    if not head or not base:
        return False, "refusing PR: head and base branches are required"
    if head == base:
        msg = f"refusing PR: head branch '{head}' equals base branch '{base}'"
        log(f"[{repo_name}] {msg}")
        return False, msg
    if head in PROTECTED_BRANCHES:
        msg = f"refusing PR from protected branch '{head}'"
        log(f"[{repo_name}] {msg}")
        return False, msg
    if not shutil.which("gh"):
        msg = "gh CLI not found on PATH; skipping PR creation"
        log(f"[{repo_name}] WARNING: {msg}")
        return False, msg

    try:
        existing = run_cmd(["gh", "pr", "view", head, "--json", "url", "-q", ".url"], repo, 30)
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"gh pr view failed: {exc}"
        log(f"[{repo_name}] WARNING: {msg}")
        return False, msg
    existing_url = (existing.stdout or "").strip()
    if existing.returncode == 0 and existing_url:
        log(f"[{repo_name}] PR already exists for '{head}': {existing_url}")
        return True, existing_url
    view_out = f"{existing.stdout or ''}\n{existing.stderr or ''}".strip()
    if existing.returncode != 0 and _gh_auth_error(view_out):
        msg = "gh CLI is not authenticated; skipping PR creation"
        log(f"[{repo_name}] WARNING: {msg}")
        return False, msg

    try:
        created = run_cmd(
            [
                "gh",
                "pr",
                "create",
                "--base",
                base,
                "--head",
                head,
                "--title",
                title,
                "--body",
                body,
            ],
            repo,
            60,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        msg = f"gh pr create failed: {exc}"
        log(f"[{repo_name}] WARNING: {msg}")
        return False, msg
    if created.returncode == 0:
        lines = [line.strip() for line in (created.stdout or "").splitlines() if line.strip()]
        url = lines[-1] if lines else ""
        log(f"[{repo_name}] created PR for '{head}' -> '{base}': {url}")
        return True, url
    err = f"{created.stdout or ''}\n{created.stderr or ''}".strip()
    if _gh_auth_error(err):
        msg = "gh CLI is not authenticated; skipping PR creation"
    else:
        msg = f"gh pr create failed: {_truncate_detail(err, 300)}"
    log(f"[{repo_name}] WARNING: {msg}")
    return False, msg


def _classify_pr_check(check: dict[str, Any]) -> str:
    bucket = str(check.get("bucket") or "").strip().lower()
    state = str(check.get("state") or "").strip().lower()
    if bucket == "pass" or state in {"success", "successful", "passed", "pass"}:
        return "pass"
    if bucket == "fail" or state in {
        "failure",
        "failed",
        "error",
        "timed_out",
        "startup_failure",
        "cancelled",
        "canceled",
        "action_required",
    }:
        return "fail"
    if bucket in {"skipping", "skip"} or state in {"skipped", "neutral"}:
        return "skip"
    if bucket in {"cancel"}:
        return "fail"
    return "pending"


def poll_pr_checks(
    repo: pathlib.Path,
    pr_url_or_branch: str,
    timeout_sec: int,
    poll_sec: int,
) -> tuple[str, str]:
    """Poll `gh pr checks` until checks settle or timeout.

    Returns (status, detail) where status is one of 'passed', 'failed',
    'timeout', or 'unavailable' and detail is a concise truncated failure text.
    """
    ref = str(pr_url_or_branch or "").strip()
    if not ref:
        return "unavailable", "no PR reference provided"
    if not shutil.which("gh"):
        return "unavailable", "gh CLI not found on PATH"
    timeout = max(0, _resolve_opt_int(timeout_sec, 900))
    poll = max(1, _resolve_opt_int(poll_sec, 30))
    deadline = time.monotonic() + timeout
    last_detail = ""

    while True:
        if stop_requested():
            return "stopped", "graceful stop requested"
        cmd_timeout = min(60, max(10, poll))
        try:
            res = run_cmd(["gh", "pr", "checks", ref, "--json", "name,state,bucket,link"], repo, cmd_timeout)
        except (OSError, subprocess.SubprocessError) as exc:
            return "unavailable", _truncate_detail(f"gh pr checks failed: {exc}", 300)

        raw = (res.stdout or "").strip()
        checks: list[Any] | None = None
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list):
                    checks = parsed
            except json.JSONDecodeError:
                checks = None
        if checks is None:
            combined = f"{res.stdout or ''}\n{res.stderr or ''}".strip()
            if _gh_auth_error(combined):
                return "unavailable", "gh CLI is not authenticated"
            return "unavailable", _truncate_detail(f"gh pr checks unavailable: {combined}", 300)

        if not checks:
            last_detail = "no checks reported yet"
        else:
            failures: list[str] = []
            pending: list[str] = []
            for check in checks:
                if not isinstance(check, dict):
                    continue
                kind = _classify_pr_check(check)
                label = str(check.get("name") or check.get("workflow") or "check").strip()
                state = str(check.get("state") or "").strip()
                if kind == "fail":
                    failures.append(f"{label} ({state or 'failed'})")
                elif kind == "pending":
                    pending.append(label)
            if failures:
                return "failed", _truncate_detail("; ".join(failures), 400)
            if not pending:
                return "passed", ""
            last_detail = f"pending checks: {', '.join(pending)}"

        if time.monotonic() >= deadline:
            return "timeout", _truncate_detail(last_detail or f"timed out after {timeout}s", 300)
        if sleep_or_stop(poll):
            return "stopped", "graceful stop requested"



def git_branch(repo: pathlib.Path) -> str:
    r = run_cmd(["git", "branch", "--show-current"], repo, 15)
    return r.stdout.strip()


def git_head(repo: pathlib.Path) -> str:
    r = run_cmd(["git", "rev-parse", "HEAD"], repo, 15)
    return r.stdout.strip() if r.returncode == 0 else ""


def git_is_dirty(repo: pathlib.Path) -> bool:
    r = run_cmd(["git", "status", "--porcelain"], repo, 15)
    return bool(r.stdout.strip())


_SCOPE_GUARD_KEYS = ("max_files_changed", "max_lines_changed", "allowed_paths", "forbidden_paths")


def _scope_setting(task_cfg: dict[str, Any], proj: dict[str, Any], cfg: dict[str, Any], key: str) -> Any:
    for source in (task_cfg, proj, cfg):
        if isinstance(source, dict) and key in source:
            return source.get(key)
    return None


def _scope_int_setting(value: Any) -> int:
    if value is None or value == "":
        return 0
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return 0


def _scope_path_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        parts = [value.strip()]
    elif isinstance(value, (list, tuple)):
        parts = [str(item).strip() for item in value]
    else:
        parts = [str(value).strip()]
    return [part for part in parts if part]


def _scope_path_matches(path: str, patterns: list[str]) -> bool:
    for pattern in patterns:
        if pattern.endswith("/"):
            prefix = pattern.rstrip("/")
            if path == prefix or path.startswith(pattern):
                return True
        elif fnmatch.fnmatch(path, pattern):
            return True
    return False


def _diff_scope_changed_files(repo: pathlib.Path) -> tuple[list[str], list[str]]:
    r = run_cmd(["git", "status", "--porcelain", "-z", "--untracked-files=all"], repo, 30)
    if r.returncode != 0:
        return [], []
    changed: list[str] = []
    untracked: list[str] = []
    seen: set[str] = set()
    tokens = (r.stdout or "").split("\0")
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        xy = entry[:2]
        path = entry[3:]
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            i += 1  # skip the original path token for rename/copy entries
        if path and path not in seen:
            seen.add(path)
            changed.append(path)
        if xy == "??" and path:
            untracked.append(path)
    return changed, untracked


def _diff_scope_line_total(repo: pathlib.Path, untracked: list[str]) -> int:
    adds = 0
    dels = 0
    r = run_cmd(["git", "diff", "--numstat", "-z", "HEAD"], repo, 30)
    if r.returncode != 0:
        r = run_cmd(["git", "diff", "--numstat", "-z"], repo, 30)
    if r.returncode == 0 and r.stdout:
        tokens = r.stdout.split("\0")
        i = 0
        while i < len(tokens):
            tok = tokens[i]
            i += 1
            if not tok:
                continue
            parts = tok.split("\t", 2)
            if len(parts) < 3:
                continue
            add_s, del_s, path = parts
            if path == "":
                i += 2  # rename/copy: old and new path tokens follow
                continue
            try:
                adds += int(add_s)
            except ValueError:
                pass  # binary files report "-"
            try:
                dels += int(del_s)
            except ValueError:
                pass
    for rel in untracked:
        try:
            data = (repo / rel).read_bytes()
        except OSError:
            continue
        if b"\0" in data:
            continue
        adds += len(data.splitlines())
    return adds + dels


def check_diff_scope_guardrails(
    repo: pathlib.Path,
    task_cfg: dict[str, Any] | None,
    proj: dict[str, Any] | None,
    cfg: dict[str, Any] | None,
) -> list[str]:
    """Return scope-guardrail violation messages for the current worktree diff.

    Settings resolve task -> project -> global; unset/empty values disable a check.
    Pure helper: only reads git/worktree state, never mutates the repo.
    """
    task_cfg = task_cfg if isinstance(task_cfg, dict) else {}
    proj = proj if isinstance(proj, dict) else {}
    cfg = cfg if isinstance(cfg, dict) else {}

    max_files = _scope_int_setting(_scope_setting(task_cfg, proj, cfg, "max_files_changed"))
    max_lines = _scope_int_setting(_scope_setting(task_cfg, proj, cfg, "max_lines_changed"))
    allowed_paths = _scope_path_list(_scope_setting(task_cfg, proj, cfg, "allowed_paths"))
    forbidden_paths = _scope_path_list(_scope_setting(task_cfg, proj, cfg, "forbidden_paths"))

    if max_files <= 0 and max_lines <= 0 and not allowed_paths and not forbidden_paths:
        return []

    files, untracked = _diff_scope_changed_files(repo)
    violations: list[str] = []

    if max_files > 0 and len(files) > max_files:
        preview = ", ".join(files[:10]) + ("..." if len(files) > 10 else "")
        violations.append(
            f"Diff scope guardrail: {len(files)} changed file(s) exceeds "
            f"max_files_changed={max_files} ({preview})"
        )

    if max_lines > 0:
        total_lines = _diff_scope_line_total(repo, untracked)
        if total_lines > max_lines:
            violations.append(
                f"Diff scope guardrail: {total_lines} changed line(s) "
                f"(additions+deletions) exceeds max_lines_changed={max_lines}"
            )

    if allowed_paths:
        for path in files:
            if not _scope_path_matches(path, allowed_paths):
                violations.append(
                    f"Diff scope guardrail: changed path '{path}' is outside allowed_paths"
                )

    if forbidden_paths:
        for path in files:
            if _scope_path_matches(path, forbidden_paths):
                violations.append(
                    f"Diff scope guardrail: changed path '{path}' matches forbidden_paths"
                )

    return violations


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


def is_recoverable_task_branch(branch: str, default_branch: str) -> bool:
    """True when recovery may switch from branch back to default_branch.

    Any non-default, non-protected branch on an orchestrator-managed repo is
    treated as a task branch, including crashes before active_task was saved.
    """
    branch = branch.strip()
    return bool(branch) and branch != default_branch and branch not in PROTECTED_BRANCHES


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


def load_queue_document(qpath: pathlib.Path) -> tuple[list[Any], dict[str, Any] | None]:
    """Load queue items and the optional wrapper document.

    Returns ``(items, wrapper)`` where ``wrapper`` is the original
    ``{"tasks": [...]}`` object (preserving unknown metadata fields) or None
    for a plain list file.
    """
    if not qpath.exists():
        return [], None
    data = json.loads(qpath.read_text(encoding="utf-8"))
    if isinstance(data, list):
        return data, None
    if isinstance(data, dict) and isinstance(data.get("tasks"), list):
        return data["tasks"], data
    raise ValueError(f"Queue file {qpath} must be a JSON list or {{\"tasks\": [...]}}")


def load_queue(qpath: pathlib.Path) -> list[Any]:
    items, _ = load_queue_document(qpath)
    return items


def save_queue(
    qpath: pathlib.Path,
    items: list[Any],
    wrapper: dict[str, Any] | None = None,
) -> None:
    """Atomically write queue items, preserving an optional wrapper and its fields."""
    if wrapper is not None:
        document = dict(wrapper)
        document["tasks"] = items
        save_json_atomic(qpath, document)
    else:
        save_json_atomic(qpath, items)


def _to_str_list(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, str):
        stripped = value.strip()
        return [stripped] if stripped else []
    if isinstance(value, (list, tuple)):
        return [str(item).strip() for item in value if str(item).strip()]
    return [str(value).strip()] if str(value).strip() else []


def normalize_task_tier(value: Any) -> str:
    """Normalize a queue task tier tag.

    ``architecture`` tasks (architectural / refactoring / core-logic work) are
    restricted to the ``architecture_tier_models`` allowlist in pick_models();
    ``small`` tasks (boilerplate, tests, formatting, simple bug fixes) use the
    normal chain and may spill over to smaller/free fallback models. Anything
    else (including unset, for legacy queues) is standard/unrestricted ("").
    """
    tier = str(value or "").strip().lower()
    if tier in {"architecture", "arch", "refactor", "refactoring", "complex", "large"}:
        return "architecture"
    if tier in {"small", "trivial", "boilerplate", "minor"}:
        return "small"
    return ""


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
            "depends_on": [],
            "tier": "",
            "test_cmd": proj.get("test_cmd", ""),
            "branch": "",
            "base_branch": default_branch,
            "status": "pending",
        }
    title = str(entry.get("title") or entry.get("task_id") or "task").strip()
    tid = slugify_task_id(str(entry.get("task_id") or title))
    depends_on: list[str] = []
    for raw_dep in _to_str_list(entry.get("depends_on")):
        dep = slugify_task_id(raw_dep)
        if dep and dep not in depends_on:
            depends_on.append(dep)
    normalized = {
        "task_id": tid,
        "title": title,
        "instructions": str(entry.get("instructions") or title),
        "acceptance_criteria": _to_str_list(entry.get("acceptance_criteria")),
        "files_to_check": _to_str_list(entry.get("files_to_check")),
        "depends_on": depends_on,
        "tier": normalize_task_tier(entry.get("tier")),
        "test_cmd": str(entry.get("test_cmd") or proj.get("test_cmd") or "").strip(),
        "branch": str(entry.get("branch") or "").strip(),
        "base_branch": str(entry.get("base_branch") or default_branch).strip(),
        "status": str(entry.get("status") or "pending"),
    }
    for opt_key in ("open_pr", "wait_for_ci", "ci_timeout_sec", "ci_poll_sec"):
        if entry.get(opt_key) is not None:
            normalized[opt_key] = entry[opt_key]
    for key in _SCOPE_GUARD_KEYS:
        if key in entry:
            normalized[key] = entry[key]
    if isinstance(entry.get("push_pending"), dict):
        normalized["push_pending"] = dict(entry["push_pending"])
    return normalized


def _push_pending_blocks_claim(nt: dict[str, Any]) -> bool:
    marker = nt.get("push_pending")
    if not isinstance(marker, dict):
        return False
    due, _ = push_pending_is_due(marker)
    return not due


def _queue_task_index(items: list[Any], target: str, proj: dict[str, Any]) -> int | None:
    for idx, raw in enumerate(items):
        if normalize_task(raw, proj)["task_id"] == target:
            return idx
    return None


def pop_next_queued_task(
    qpath: pathlib.Path,
    proj: dict[str, Any],
    pstate: dict[str, Any],
    *,
    claim: bool = False,
) -> tuple[int, dict[str, Any], list[Any]] | None:
    """Select the next pending queue task, optionally claiming it as in_progress.

    Selection and the in_progress transition happen atomically under the
    cross-process queue lock, and the update is keyed by task_id so a
    concurrent reorder/archive cannot target a different item.
    """
    if not qpath.exists():
        return None
    # Snapshot state-derived IDs before taking the queue lock (lock ordering:
    # never acquire queue_lock() while holding _STATE_MEM_LOCK).
    with _STATE_MEM_LOCK:
        completed_ids = {t.get("task_id") for t in pstate.get("completed", [])}
        blocked_ids = {t.get("task_id") for t in pstate.get("blocked", [])}
    with queue_lock(qpath):
        if not qpath.exists():
            return None
        items, wrapper = load_queue_document(qpath)
        normalized = [normalize_task(raw, proj) for raw in items]
        done_ids = completed_ids | {nt["task_id"] for nt in normalized if nt["status"] == "done"}
        items_by_id: dict[str, dict[str, Any]] = {}
        for nt in normalized:
            items_by_id.setdefault(nt["task_id"], nt)
        name = proj.get("name", "?")
        for idx, nt in enumerate(normalized):
            if nt["status"] != "pending" or nt["task_id"] in completed_ids or nt["task_id"] in blocked_ids:
                continue
            deps = nt.get("depends_on") or []
            if deps:
                unmet: list[str] = []
                for dep in deps:
                    if dep in done_ids:
                        continue
                    if dep == nt["task_id"]:
                        unmet.append(f"{dep} (self-dependency)")
                        continue
                    dep_item = items_by_id.get(dep)
                    dep_status = dep_item.get("status") if isinstance(dep_item, dict) else None
                    if dep in blocked_ids or dep_status == "blocked":
                        unmet.append(f"{dep} (blocked)")
                    elif dep_item is None:
                        unmet.append(f"{dep} (missing)")
                    else:
                        unmet.append(f"{dep} ({dep_status or 'pending'})")
                if unmet:
                    detail = ", ".join(unmet)
                    log_key = f"depends:{name}:{nt['task_id']}"
                    if _LAST_LOGGED_SKIP.get(log_key) != detail:
                        _LAST_LOGGED_SKIP[log_key] = detail
                        log(f"[{name}] WAITING task '{nt['task_id']}': unmet dependencies: {detail}")
                    continue
            if claim:
                if _push_pending_blocks_claim(nt):
                    # Push retry not due yet: caller returns retry_later; leave pending.
                    return idx, nt, items
                item = dict(items[idx]) if isinstance(items[idx], dict) else {}
                item.update(nt)
                item["status"] = "in_progress"
                item["updated_at"] = now_iso()
                items[idx] = item
                save_queue(qpath, items, wrapper)
                nt = dict(nt)
                nt["status"] = "in_progress"
                nt["updated_at"] = item["updated_at"]
                return idx, nt, items
            return idx, nt, items
        return None


def requeue_task(proj: dict[str, Any], cfg: dict[str, Any], task_id: str) -> int:
    """Reset a blocked/in_progress queue task to pending and clear state blocked entry."""
    name = proj["name"]
    raw_target = str(task_id).strip()
    target = slugify_task_id(raw_target)
    qpath = resolve_queue_path(proj, cfg)
    # Lock ordering: state_lock() before queue_lock().
    with state_lock(), queue_lock(qpath):
        if not qpath.exists():
            log(f"[{name}] ERROR: cannot requeue '{task_id}': queue file not found: {qpath}")
            return 1
        try:
            items, wrapper = load_queue_document(qpath)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            log(f"[{name}] ERROR: cannot read queue {qpath}: {exc}")
            return 1
        match_idx: int | None = None
        matched: dict[str, Any] | None = None
        for idx, raw in enumerate(items):
            nt = normalize_task(raw, proj)
            if nt["task_id"] == target:
                match_idx, matched = idx, nt
                break
        if match_idx is None or matched is None:
            log(f"[{name}] ERROR: task '{task_id}' not found in queue {qpath}")
            return 1
        old_status = matched["status"]
        if old_status not in {"blocked", "in_progress", "pending"}:
            log(f"[{name}] ERROR: task '{matched['task_id']}' has status '{old_status}' and cannot be requeued")
            return 1
        raw_item = items[match_idx]
        item = dict(raw_item) if isinstance(raw_item, dict) else {}
        item.update(matched)
        previous_error = item.get("last_error")
        if previous_error in (None, "", []):
            previous_issues = item.get("issues")
            if previous_issues not in (None, "", []):
                previous_error = previous_issues
        if previous_error not in (None, "", []):
            item["previous_error"] = previous_error
        item.pop("last_error", None)
        item.pop("issues", None)
        item["status"] = "pending"
        item["updated_at"] = now_iso()
        items[match_idx] = item
        save_queue(qpath, items, wrapper)

        state = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
        projects_state = state.setdefault("projects", {})
        pstate = projects_state.setdefault(name, {"completed": [], "blocked": []})
        blocked = pstate.get("blocked")
        if isinstance(blocked, list):
            def _matches(entry: Any) -> bool:
                if not isinstance(entry, dict):
                    return False
                entry_tid = entry.get("task_id")
                if entry_tid is None:
                    return False
                entry_str = str(entry_tid)
                return entry_str == raw_target or slugify_task_id(entry_str) == target
            pstate["blocked"] = [b for b in blocked if not _matches(b)]
        save_json_atomic(STATE_PATH, state)
    log(f"[{name}] REQUEUED task '{target}' ({old_status} -> pending); removed from state blocked list")
    return 0


_RECONCILE_BLOCKED_META_KEYS = (
    "last_error",
    "issues",
    "branch",
    "commit_msg",
    "commit",
    "guard_failure",
    "pushed",
    "pr_url",
    "ci_status",
    "round",
    "attempts",
    "max_attempts",
    "guard_output",
)
_RECONCILE_COMPLETED_META_KEYS = (
    "branch",
    "commit_msg",
    "commit",
    "pushed",
    "pr_url",
    "ci_status",
)


def _state_progress_entry_ids(entries: Any) -> set[str]:
    ids: set[str] = set()
    if not isinstance(entries, list):
        return ids
    for entry in entries:
        if isinstance(entry, dict) and entry.get("task_id") is not None:
            tid = str(entry.get("task_id")).strip()
            if tid:
                ids.add(slugify_task_id(tid))
    return ids


def _state_progress_entry_by_id(entries: Any) -> dict[str, dict[str, Any]]:
    mapping: dict[str, dict[str, Any]] = {}
    if not isinstance(entries, list):
        return mapping
    for entry in entries:
        if isinstance(entry, dict) and entry.get("task_id") is not None:
            tid = slugify_task_id(str(entry.get("task_id")))
            mapping.setdefault(tid, entry)
    return mapping


def _blocked_entry_from_queue_task(nt: dict[str, Any]) -> dict[str, Any]:
    issues = _to_str_list(nt.get("issues"))
    last_error = str(nt.get("last_error") or (issues[0] if issues else "") or "blocked")
    entry: dict[str, Any] = {
        "task_id": nt["task_id"],
        "title": str(nt.get("title") or nt["task_id"]),
        "source": "reconcile",
        "at": str(nt.get("updated_at") or now_iso()),
        "last_error": last_error,
        "issues": issues or [last_error],
    }
    for key in _RECONCILE_BLOCKED_META_KEYS:
        value = nt.get(key)
        if value is not None:
            entry.setdefault(key, value)
    return entry


def _completed_entry_from_queue_task(nt: dict[str, Any]) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "task_id": nt["task_id"],
        "title": str(nt.get("title") or nt["task_id"]),
        "source": "reconcile",
        "at": str(nt.get("updated_at") or now_iso()),
        "pushed": bool(nt.get("pushed", True)),
    }
    for key in _RECONCILE_COMPLETED_META_KEYS:
        value = nt.get(key)
        if value is not None:
            entry.setdefault(key, value)
    return entry


def _reconcile_project_state(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    *,
    apply: bool,
) -> dict[str, Any]:
    name = str(proj.get("name", "?"))
    qpath = resolve_queue_path(proj, cfg)
    report: dict[str, Any] = {
        "project": name,
        "queue_path": str(qpath),
        "pending_blocked_conflicts": [],
        "blocked_missing_state": [],
        "orphaned_in_progress": [],
        "completed_mismatches": [],
        "repairs": [],
        "clean": True,
        "drift": False,
    }
    projects_state = state.get("projects")
    if apply:
        if not isinstance(projects_state, dict):
            projects_state = {}
            state["projects"] = projects_state
        pstate = projects_state.setdefault(name, {"completed": [], "blocked": []})
        if not isinstance(pstate, dict):
            pstate = {"completed": [], "blocked": []}
            projects_state[name] = pstate
        pstate.setdefault("completed", [])
        pstate.setdefault("blocked", [])
    else:
        pstate = (
            projects_state.get(name)
            if isinstance(projects_state, dict) and isinstance(projects_state.get(name), dict)
            else {}
        )

    if qpath.exists():
        try:
            items, wrapper = load_queue_document(qpath)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
            report["error"] = f"cannot read queue {qpath}: {exc}"
            report["clean"] = False
            report["drift"] = True
            return report
    else:
        items, wrapper = [], None
    if not items:
        return report

    normalized = [normalize_task(raw, proj) for raw in items]
    completed_entries = pstate.get("completed") if isinstance(pstate.get("completed"), list) else []
    blocked_entries = pstate.get("blocked") if isinstance(pstate.get("blocked"), list) else []
    completed_ids = _state_progress_entry_ids(completed_entries)
    blocked_ids = _state_progress_entry_ids(blocked_entries)
    blocked_by_id = _state_progress_entry_by_id(blocked_entries)

    remove_blocked_ids: set[str] = set()
    add_blocked_entries: list[dict[str, Any]] = []
    add_completed_entries: list[dict[str, Any]] = []
    queue_updates: list[tuple[int, str, dict[str, Any]]] = []

    for idx, nt in enumerate(normalized):
        raw_item = items[idx]
        task: dict[str, Any] = dict(raw_item) if isinstance(raw_item, dict) else {}
        task.update(nt)
        tid = nt["task_id"]
        title = str(task.get("title") or tid)
        status = str(task.get("status") or "pending")

        if status == "in_progress":
            report["orphaned_in_progress"].append(
                {"task_id": tid, "title": title, "queue_status": status}
            )
            if apply:
                if tid in completed_ids:
                    queue_updates.append(
                        (idx, "done", {"last_error": None, "push_pending": None})
                    )
                    report["repairs"].append(
                        f"marked orphaned in_progress '{tid}' as done (already in state completed)"
                    )
                elif tid in blocked_ids:
                    state_blocked = blocked_by_id.get(tid, {})
                    extra: dict[str, Any] = {}
                    if task.get("last_error") is None and state_blocked.get("last_error"):
                        extra["last_error"] = state_blocked.get("last_error")
                    if not task.get("issues") and state_blocked.get("issues"):
                        extra["issues"] = state_blocked.get("issues")
                    queue_updates.append((idx, "blocked", extra))
                    report["repairs"].append(
                        f"marked orphaned in_progress '{tid}' as blocked (already in state blocked)"
                    )
                else:
                    queue_updates.append(
                        (
                            idx,
                            "pending",
                            {
                                "last_error": "interrupted_before_completion",
                                "recovered_at": now_iso(),
                            },
                        )
                    )
                    report["repairs"].append(
                        f"reset orphaned in_progress '{tid}' to pending "
                        "(last_error=interrupted_before_completion)"
                    )
            continue

        if status == "done":
            if tid not in completed_ids:
                report["completed_mismatches"].append(
                    {
                        "task_id": tid,
                        "title": title,
                        "kind": "queue_done_missing_state",
                        "queue_status": status,
                    }
                )
                if apply:
                    entry = _completed_entry_from_queue_task(task)
                    add_completed_entries.append(entry)
                    completed_ids.add(tid)
                    report["repairs"].append(
                        f"added '{tid}' to state completed (queue status done)"
                    )
            continue

        if tid in completed_ids:
            report["completed_mismatches"].append(
                {
                    "task_id": tid,
                    "title": title,
                    "kind": "state_completed_queue_not_done",
                    "queue_status": status,
                }
            )
            if apply:
                queue_updates.append((idx, "done", {"last_error": None, "push_pending": None}))
                report["repairs"].append(
                    f"marked queue item '{tid}' done (already in state completed)"
                )
            continue

        if status == "blocked" and tid not in blocked_ids:
            issues = _to_str_list(task.get("issues"))
            last_error = str(task.get("last_error") or (issues[0] if issues else "") or "blocked")
            report["blocked_missing_state"].append(
                {
                    "task_id": tid,
                    "title": title,
                    "last_error": last_error,
                    "issues": issues or [last_error],
                }
            )
            if apply:
                entry = _blocked_entry_from_queue_task(task)
                add_blocked_entries.append(entry)
                blocked_ids.add(tid)
                report["repairs"].append(
                    f"added '{tid}' to state blocked from queue metadata (last_error={last_error})"
                )
            continue

        if status == "pending" and tid in blocked_ids:
            report["pending_blocked_conflicts"].append(
                {"task_id": tid, "title": title, "queue_status": status}
            )
            if apply:
                remove_blocked_ids.add(tid)
                report["repairs"].append(
                    f"removed '{tid}' from state blocked (queue status pending wins on apply)"
                )
            continue

    has_drift = any(
        report[key]
        for key in (
            "pending_blocked_conflicts",
            "blocked_missing_state",
            "orphaned_in_progress",
            "completed_mismatches",
        )
    )
    report["drift"] = has_drift
    report["clean"] = not has_drift

    if not apply:
        return report

    state_changed = False
    queue_changed = False
    if remove_blocked_ids and isinstance(pstate.get("blocked"), list):
        filtered = [
            entry
            for entry in pstate["blocked"]
            if not (
                isinstance(entry, dict)
                and entry.get("task_id") is not None
                and slugify_task_id(str(entry.get("task_id"))) in remove_blocked_ids
            )
        ]
        if len(filtered) != len(pstate["blocked"]):
            state_changed = True
        pstate["blocked"] = filtered
    if add_blocked_entries:
        blocked_list = pstate.get("blocked")
        if not isinstance(blocked_list, list):
            blocked_list = []
            pstate["blocked"] = blocked_list
        blocked_list.extend(add_blocked_entries)
        state_changed = True
    if add_completed_entries:
        completed_list = pstate.get("completed")
        if not isinstance(completed_list, list):
            completed_list = []
            pstate["completed"] = completed_list
        completed_list.extend(add_completed_entries)
        state_changed = True
    if queue_updates:
        for idx, new_status, extra in queue_updates:
            raw = items[idx]
            item = dict(raw) if isinstance(raw, dict) else {}
            item.update(normalized[idx])
            item["status"] = new_status
            item["updated_at"] = now_iso()
            for key, value in extra.items():
                if value is None:
                    item.pop(key, None)
                else:
                    item[key] = value
            items[idx] = item
            queue_changed = True
        if queue_changed:
            save_queue(qpath, items, wrapper)
    report["state_changed"] = state_changed
    return report


def reconcile_project(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    *,
    apply: bool = False,
) -> dict[str, Any]:
    """Report (or with apply=True repair) queue/state drift for one project."""
    qpath = resolve_queue_path(proj, cfg)
    if apply and qpath.exists():
        with queue_lock(qpath):
            return _reconcile_project_state(proj, cfg, state, apply=True)
    return _reconcile_project_state(proj, cfg, state, apply=apply)


def reconcile_projects(
    projects: list[dict[str, Any]],
    cfg: dict[str, Any],
    *,
    state: dict[str, Any] | None = None,
    apply: bool = False,
) -> dict[str, Any]:
    """Report or repair queue/state drift for projects (no proxy/LLM required)."""
    if not apply:
        loaded = state
        if loaded is None:
            loaded = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
        if not isinstance(loaded, dict):
            loaded = {"projects": {}}
        reports = [
            reconcile_project(proj, cfg, loaded, apply=False) for proj in projects
        ]
        return {
            "projects": reports,
            "applied": False,
            "had_drift": any(bool(r.get("drift")) for r in reports),
            "repairs_applied": 0,
            "errors": [str(r.get("project")) for r in reports if r.get("error")],
        }
    with state_lock():
        disk_state = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
        if not isinstance(disk_state, dict):
            disk_state = {"projects": {}}
        disk_state.pop(_PROGRESS_BASELINE_KEY, None)
        reports = [
            reconcile_project(proj, cfg, disk_state, apply=True) for proj in projects
        ]
        if any(r.get("state_changed") for r in reports):
            save_json_atomic(STATE_PATH, disk_state)
        return {
            "projects": reports,
            "applied": True,
            "had_drift": any(bool(r.get("drift")) for r in reports),
            "repairs_applied": sum(len(r.get("repairs", [])) for r in reports),
            "errors": [str(r.get("project")) for r in reports if r.get("error")],
        }


def reconcile_finding_lines(report: dict[str, Any]) -> list[str]:
    lines: list[str] = []
    if report.get("error"):
        lines.append(f"queue-error: {report['error']}")
    for item in report.get("pending_blocked_conflicts", []):
        lines.append(
            "pending-in-queue-but-state-blocked: "
            f"{item.get('task_id')}: {item.get('title', '')}"
        )
    for item in report.get("blocked_missing_state", []):
        lines.append(
            "blocked-in-queue-missing-from-state: "
            f"{item.get('task_id')}: {item.get('last_error', '')}"
        )
    for item in report.get("orphaned_in_progress", []):
        lines.append(
            f"orphaned-in-progress: {item.get('task_id')}: {item.get('title', '')}"
        )
    for item in report.get("completed_mismatches", []):
        lines.append(
            f"completed-mismatch ({item.get('kind', 'unknown')}): "
            f"{item.get('task_id')}: {item.get('title', '')}"
        )
    return lines


def format_reconcile_report(result: dict[str, Any]) -> str:
    mode = "apply" if result.get("applied") else "dry-run"
    lines = [f"Queue/state reconcile ({mode})"]
    for report in result.get("projects", []):
        lines.append(f"=== {report.get('project', '?')} ===")
        lines.append(f"  queue: {report.get('queue_path', '?')}")
        findings = reconcile_finding_lines(report)
        if not findings:
            lines.append("  status: clean (queue and state agree)")
        else:
            lines.append(f"  status: DRIFT ({len(findings)} finding(s))")
            for finding in findings:
                lines.append(f"    {finding}")
        repairs = report.get("repairs") or []
        if repairs:
            lines.append(f"  repairs applied: {len(repairs)}")
            for repair in repairs:
                lines.append(f"    {repair}")
    lines.append(
        f"Summary: drift={'yes' if result.get('had_drift') else 'no'} "
        f"repairs_applied={result.get('repairs_applied', 0)} "
        f"errors={len(result.get('errors', []))}"
    )
    if not result.get("applied") and result.get("had_drift"):
        lines.append("Dry-run only: no files were modified. Re-run with --reconcile --apply to repair.")
    return "\n".join(lines)


def update_queue_item_status(
    qpath: pathlib.Path,
    task_id: str,
    proj: dict[str, Any],
    status: str,
    extra: dict[str, Any] | None = None,
) -> None:
    """Update one queue entry by task_id under the cross-process queue lock.

    Re-reads the queue under the lock so concurrent reordering or archiving
    cannot redirect the update to a different item, and preserves wrapper and
    unknown fields.
    """
    target = slugify_task_id(str(task_id))
    with queue_lock(qpath):
        if not qpath.exists():
            return
        items, wrapper = load_queue_document(qpath)
        idx = _queue_task_index(items, target, proj)
        if idx is None:
            return
        existing = items[idx]
        nt = dict(existing) if isinstance(existing, dict) else {}
        nt.update(normalize_task(existing, proj))
        nt["status"] = status
        nt["updated_at"] = now_iso()
        if extra:
            for key, value in extra.items():
                if value is None:
                    nt.pop(key, None)
                else:
                    nt[key] = value
        items[idx] = nt
        save_queue(qpath, items, wrapper)


def _clear_state_push_pending(pstate: dict[str, Any], task_id: str) -> None:
    with _STATE_MEM_LOCK:
        pending = pstate.get("push_pending")
        if not isinstance(pending, dict):
            return
        pending.pop(task_id, None)
        if not pending:
            pstate.pop("push_pending", None)


def is_queue_only(proj: dict[str, Any], cfg: dict[str, Any]) -> bool:
    return bool(proj.get("queue_only", cfg.get("queue_only", True)))


def should_skip_idle_orchestrator(
    repo: pathlib.Path, pstate: dict[str, Any], cfg: dict[str, Any]
) -> tuple[bool, str]:
    with _STATE_MEM_LOCK:
        last_status = pstate.get("last_status")
        idle_head = pstate.get("idle_head")
        idle_docs_sig = pstate.get("idle_docs_sig")
        idle_since = pstate.get("idle_since")
    if last_status != "idle_none":
        return False, ""
    head = git_head(repo)
    docs_sig = planning_docs_signature(repo)
    if not idle_head or head != idle_head:
        return False, ""
    if idle_docs_sig is not None and docs_sig != idle_docs_sig:
        return False, ""

    recheck_sec = max(0, _cfg_int(cfg, "idle_recheck_sec", 0))
    if recheck_sec > 0 and idle_since:
        try:
            since = dt.datetime.fromisoformat(str(idle_since))
            elapsed = (dt.datetime.now(since.tzinfo) - since).total_seconds()
            if elapsed >= recheck_sec:
                return False, ""
            return True, f"HEAD {head[:8]} & docs unchanged (recheck in {int(recheck_sec - elapsed)}s)"
        except (TypeError, ValueError):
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


_RATE_LIMIT_TOKENS = (
    "429",
    "too many requests",
    "rate limit",
    "rate_limit",
    "rate-limited",
    "proxy_provider_cooldown",
    "tokens per minute",
)

_CONTEXT_LENGTH_TOKENS = (
    "request too large for model",
    "context length",
    "context_length_exceeded",
    "maximum context length",
    "prompt is too long",
    "input is too long",
)

_QUOTA_TOKENS = (
    "quota exceeded",
    "insufficient_quota",
    "exceeded your current quota",
    "quota exhausted",
)


def is_context_length_error(output: str) -> bool:
    """True for prompt/context-size errors (not a rate-limit condition)."""
    lower = (output or "").lower()
    return any(token in lower for token in _CONTEXT_LENGTH_TOKENS)


def is_quota_error(output: str) -> bool:
    """True for explicit quota-exhausted errors (separate from a 429 cooldown)."""
    lower = (output or "").lower()
    return any(token in lower for token in _QUOTA_TOKENS)


def is_rate_limit_error(output: str) -> bool:
    """True only for rate-limit/throttling errors.

    Context-size errors (e.g. ``request too large for model``) and explicit
    quota conditions are excluded so they do not trigger a 429 cooldown loop.
    """
    if is_context_length_error(output) or is_quota_error(output):
        return False
    lower = (output or "").lower()
    return any(token in lower for token in _RATE_LIMIT_TOKENS)


_RATE_LIMIT_ABORT_TOKENS = (
    "429",
    "too many requests",
    "rate limit",
    "rate_limit",
    "rate-limited",
    "proxy_provider_cooldown",
    "tokens per minute",
    "fail-fast",
    "fail_fast",
    "hard-429",
)


def count_rate_limit_abort_hits(output: str) -> int:
    """Count output lines showing a rate-limit/fail-fast pattern."""
    hits = 0
    for line in (output or "").splitlines():
        if is_context_length_error(line) or is_quota_error(line):
            continue
        lower = line.lower()
        if any(token in lower for token in _RATE_LIMIT_ABORT_TOKENS):
            hits += 1
    return hits


def should_abort_rate_limited_output(
    output: str, threshold: int = _EARLY_ABORT_RATE_LIMIT_HITS
) -> bool:
    """True when output shows repeated rate-limit/fail-fast patterns."""
    limit = max(1, int(threshold))
    return count_rate_limit_abort_hits(output) >= limit


AGENT_ROLES = {
    "ao-coder": "coder",
    "ao-reviewer": "reviewer",
    "ao-orchestrator": "orchestrator",
}
ROLE_NAMES = ("coder", "reviewer", "orchestrator")


def agent_role(agent: str) -> str | None:
    return AGENT_ROLES.get(agent)


def _first_nonempty_str(*values: Any) -> str:
    for value in values:
        if isinstance(value, str) and value.strip():
            return value.strip()
    return ""


def _role_model_chain(
    cfg: dict[str, Any],
    role: str | None = None,
    proj: dict[str, Any] | None = None,
) -> tuple[str, list[str]]:
    """Resolve (primary, fallbacks) for a role without cooldown/cap filtering."""
    role = (role or "").strip().lower() or None
    proj_cfg = proj if isinstance(proj, dict) else {}

    primary = ""
    fallbacks: list[str] = []
    if role:
        primary = _first_nonempty_str(
            proj_cfg.get(f"{role}_model"),
            cfg.get(f"{role}_model"),
        )
        fallbacks = _to_str_list(proj_cfg.get(f"{role}_fallback_models"))
        if not fallbacks:
            fallbacks = _to_str_list(cfg.get(f"{role}_fallback_models"))
    primary = primary or cfg["primary_model"]
    if not fallbacks:
        fallbacks = _to_str_list(cfg.get("fallback_models"))
    return primary, fallbacks


DEFAULT_ARCHITECTURE_TIER_MODELS = [
    "tokenrouter-local/deepseek/deepseek-v4.1-flash-1214-free",
    "groq-local/openai/gpt-oss-120b",
    "opencode/deepseek-v4.1-flash-free",
]


def _architecture_tier_models(cfg: dict[str, Any]) -> list[str]:
    """Models permitted for architecture-tier tasks (architecture_tier_models cfg)."""
    models = _to_str_list(cfg.get("architecture_tier_models"))
    return models or list(DEFAULT_ARCHITECTURE_TIER_MODELS)


def _candidate_models(
    cfg: dict[str, Any],
    role: str | None = None,
    proj: dict[str, Any] | None = None,
    tier: str | None = None,
) -> list[str]:
    """All configured models for a role, ignoring cooldown/cap filtering."""
    if normalize_task_tier(tier) == "architecture":
        return _architecture_tier_models(cfg)
    primary, fallbacks = _role_model_chain(cfg, role=role, proj=proj)
    models = [primary]
    for fb in fallbacks:
        if fb not in models:
            models.append(fb)
    return models


def _cooldown_active_until(cooldowns: Any, model: str, now_ts: float) -> float:
    """Return the active cooldown deadline for model, or 0.0 when not cooling down."""
    if not isinstance(cooldowns, dict):
        return 0.0
    try:
        until = float(cooldowns.get(model, 0) or 0)
    except (TypeError, ValueError):
        return 0.0
    return until if until > now_ts else 0.0


def _earliest_cooldown_wait_sec(state: dict[str, Any], candidates: list[str]) -> float:
    """Seconds until the earliest candidate model cooldown expires (0 if none active)."""
    with _STATE_MEM_LOCK:
        cooldowns = state.get("model_cooldowns")
        snapshot = dict(cooldowns) if isinstance(cooldowns, dict) else {}
    now_ts = time.time()
    waits: list[float] = []
    for model in candidates:
        until = _cooldown_active_until(snapshot, model, now_ts)
        if until > 0:
            waits.append(until - now_ts)
    return min(waits) if waits else 0.0


def pick_models(
    cfg: dict[str, Any],
    state: dict[str, Any],
    role: str | None = None,
    proj: dict[str, Any] | None = None,
    tier: str | None = None,
) -> list[str]:
    primary, fallbacks = _role_model_chain(cfg, role=role, proj=proj)

    models = [primary]
    with _STATE_MEM_LOCK:
        daily = state.setdefault("daily_usage", {})
        if not isinstance(daily, dict):
            daily = {}
            state["daily_usage"] = daily
        day_key = today_str()
        day_entry = daily.get(day_key)
        opencode_used = 0
        if isinstance(day_entry, dict):
            try:
                opencode_used = int(day_entry.get("opencode_free_calls", 0) or 0)
            except (TypeError, ValueError):
                opencode_used = 0
        cap = max(0, _cfg_int(cfg, "max_opencode_free_calls_per_day", 30))
        cooldowns = state.get("model_cooldowns")
        if not isinstance(cooldowns, dict):
            cooldowns = {}
        quota_cooldowns = state.get("model_quota_cooldowns")
        if not isinstance(quota_cooldowns, dict):
            quota_cooldowns = {}
        now_ts = time.time()
        primary_cooled = bool(_cooldown_active_until(cooldowns, primary, now_ts))

        for fb in fallbacks:
            if fb in models:
                continue
            if is_opencode_free_model(fb) and opencode_used >= cap:
                continue
            if _cooldown_active_until(cooldowns, fb, now_ts) or _cooldown_active_until(
                quota_cooldowns, fb, now_ts
            ):
                continue
            models.append(fb)

        # A quota-exhausted primary is not a transient cooldown: skip it
        # entirely rather than retrying it as the last fallback.
        if _cooldown_active_until(quota_cooldowns, primary, now_ts):
            models = [m for m in models if m != primary]

        # A rate-limited primary is skipped just like a cooling fallback while
        # its cooldown is active; if no healthy candidate remains, the chain is
        # empty and invoke_opencode() waits for the earliest cooldown to expire
        # instead of invoking a model that is still cooling down.
        if primary_cooled:
            models = [m for m in models if m != primary]

        # Architecture-tier tasks must never spill over to smaller models:
        # restrict to the allowlist (role order first, then any allowlisted
        # models missing from the role chain), still honoring cooldowns/caps.
        # An empty result means "pause": invoke_opencode() waits for the
        # earliest allowlisted cooldown to expire instead of using a small model.
        if normalize_task_tier(tier) == "architecture":
            allow = _architecture_tier_models(cfg)
            allow_set = set(allow)
            ordered = [m for m in models if m in allow_set]
            for m in allow:
                if m not in ordered:
                    ordered.append(m)
            models = []
            for m in ordered:
                if is_opencode_free_model(m) and opencode_used >= cap:
                    continue
                if _cooldown_active_until(cooldowns, m, now_ts) or _cooldown_active_until(
                    quota_cooldowns, m, now_ts
                ):
                    continue
                models.append(m)
    return models


def _all_configured_models(cfg: dict[str, Any]) -> list[str]:
    """Every configured runner model across roles, tiers, and project overrides."""
    models: list[str] = []

    def add(items: list[str]) -> None:
        for item in items:
            if isinstance(item, str) and item and item not in models:
                models.append(item)

    for role in (None,) + ROLE_NAMES:
        add(_candidate_models(cfg, role=role))
    add(_architecture_tier_models(cfg))
    projects = cfg.get("projects")
    if isinstance(projects, list):
        for proj in projects:
            if not isinstance(proj, dict):
                continue
            for role in (None,) + ROLE_NAMES:
                add(_candidate_models(cfg, role=role, proj=proj))
    return models


def _proxy_model_ref(
    model: str, provider_names: set[str]
) -> tuple[str | None, str]:
    """Map a runner model id to (proxy provider name, raw proxy model id).

    Runner ids are prefixed with the OpenCode provider name (for example
    ``tokenrouter-local/deepseek/...-free`` or ``groq-local/openai/gpt-oss-120b``);
    the proxy sees only the model id after the first slash and groups cooldowns
    by provider name (``tokenrouter``, ``openrouter``, ``groq``).
    """
    text = str(model or "").strip()
    if "/" not in text:
        return None, text
    prefix, raw_model = text.split("/", 1)
    low = prefix.lower()
    match: str | None = None
    for name in provider_names:
        norm = str(name).lower()
        if low == norm or low.startswith(norm + "-") or low.startswith(norm + "_"):
            if match is None or len(norm) > len(match):
                match = name
    if match is None:
        return None, raw_model
    return match, raw_model


def _proxy_cooldown_remaining_for_model(
    health: dict[str, Any], model: str
) -> float:
    """Active proxy cooldown seconds for a runner model (model or all-keys pool)."""
    providers = health.get("providers")
    if not isinstance(providers, dict):
        return 0.0
    provider_name, raw_model = _proxy_model_ref(model, set(providers.keys()))
    if not provider_name:
        return 0.0
    phealth = providers.get(provider_name)
    if not isinstance(phealth, dict):
        return 0.0
    remaining = 0.0
    model_cooldowns = phealth.get("model_cooldowns")
    if isinstance(model_cooldowns, dict):
        for key in (raw_model, model):
            try:
                remaining = max(remaining, float(model_cooldowns.get(key, 0) or 0))
            except (TypeError, ValueError):
                continue
    keys = phealth.get("keys")
    if isinstance(keys, list) and keys:
        key_remaining: list[float] = []
        for key in keys:
            if not isinstance(key, dict):
                key_remaining = []
                break
            try:
                key_remaining.append(float(key.get("cooldown_remaining_sec", 0) or 0))
            except (TypeError, ValueError):
                key_remaining.append(0.0)
        if key_remaining and all(value > 0 for value in key_remaining):
            remaining = max(remaining, min(key_remaining))
    return max(0.0, remaining)


def sync_proxy_model_cooldowns(
    cfg: dict[str, Any],
    state: dict[str, Any],
    models: list[str] | None = None,
) -> dict[str, float]:
    """Merge active proxy ``/health`` model/key cooldowns into runner state.

    Uses the cached ``/health`` snapshot (short TTL, short timeout) so parallel
    workers share one fetch and never pay a per-call network round-trip. Cached
    remaining cooldowns are aged by the cache age so a stale snapshot cannot
    extend a deadline, and a fresh snapshot that no longer reports a previously
    proxy-sourced cooldown clears that entry (a runner-recorded cooldown that
    extends past the proxy deadline is preserved). When the proxy is unavailable
    this is a no-op: existing runner cooldowns stay intact and tasks proceed.

    Returns the mapping of runner model -> new proxy-derived deadline (epoch s).
    """
    proxy_url = str(cfg.get("proxy_url") or DEFAULT_PROXY_URL)
    health, age = _fetch_proxy_health_cached(proxy_url, cfg)
    if not isinstance(health, dict):
        return {}
    targets: list[str] = []
    with _STATE_MEM_LOCK:
        marker = state.get(_PROXY_MODEL_COOLDOWNS_KEY)
        marker_map = dict(marker) if isinstance(marker, dict) else {}
    candidates = list(models if models is not None else _all_configured_models(cfg))
    candidates.extend(marker_map.keys())
    for model in candidates:
        if isinstance(model, str) and model and model not in targets:
            targets.append(model)
    now_ts = time.time()
    merged: dict[str, float] = {}
    with _STATE_MEM_LOCK:
        cooldowns = state.get("model_cooldowns")
        if not isinstance(cooldowns, dict):
            cooldowns = {}
            state["model_cooldowns"] = cooldowns
        new_marker: dict[str, float] = {}
        for model in targets:
            try:
                current_until = float(cooldowns.get(model, 0) or 0)
            except (TypeError, ValueError):
                current_until = 0.0
            try:
                old_proxy_until = float(marker_map.get(model, 0) or 0)
            except (TypeError, ValueError):
                old_proxy_until = 0.0
            base_until = (
                0.0
                if old_proxy_until > 0 and current_until <= old_proxy_until + 0.05
                else current_until
            )
            remaining = _proxy_cooldown_remaining_for_model(health, model)
            if remaining > 0:
                remaining = max(0.0, remaining - max(0.0, age))
            proxy_until = round(now_ts + remaining, 1) if remaining > 0 else 0.0
            final_until = max(base_until, proxy_until)
            if final_until > now_ts:
                cooldowns[model] = final_until
            else:
                cooldowns.pop(model, None)
            if proxy_until > now_ts:
                new_marker[model] = proxy_until
                merged[model] = proxy_until
            elif old_proxy_until > now_ts:
                # Keep the marker as a tombstone while it is active so a stale
                # disk merge cannot resurrect a proxy cooldown the proxy cleared.
                new_marker[model] = old_proxy_until
        if new_marker:
            state[_PROXY_MODEL_COOLDOWNS_KEY] = new_marker
        else:
            state.pop(_PROXY_MODEL_COOLDOWNS_KEY, None)
    return merged


def record_model_cooldown(
    state: dict[str, Any],
    model: str,
    seconds: int,
    *,
    field: str = "model_cooldowns",
) -> None:
    if seconds <= 0:
        return
    until = round(time.time() + seconds, 1)
    with _STATE_MEM_LOCK:
        with state_lock():
            latest = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
            cooldowns = latest.setdefault(field, {})
            cooldowns[model] = max(float(cooldowns.get(model, 0) or 0), until)
            # Prune expired entries
            now_ts = time.time()
            latest[field] = {k: v for k, v in cooldowns.items() if float(v or 0) > now_ts}
            save_json_atomic(STATE_PATH, latest)
            state[field] = latest[field]


def record_model_call(state: dict[str, Any], model: str) -> None:
    """Increment daily usage under state_lock() so concurrent discover.py cannot clobber runner state."""
    day_key = today_str()
    with _STATE_MEM_LOCK:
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


def _write_opencode_step_log(
    repo: pathlib.Path,
    label: str,
    *,
    agent: str,
    role_label: str,
    model: str,
    rc: str,
    output: str,
    extra_lines: tuple[str, ...] = (),
) -> None:
    header = f"AGENT: {agent}\nROLE: {role_label}\nMODEL: {model}\nRC: {rc}\n"
    for line in extra_lines:
        header += f"{line}\n"
    step_log = LOGS_DIR / f"{repo.name}-{label}.log"
    step_log.write_text(f"{header}\n{output}", encoding="utf-8")


def _timeout_exception_output(exc: subprocess.TimeoutExpired) -> str:
    out = _decode_process_output(getattr(exc, "output", None))
    err = _decode_process_output(getattr(exc, "stderr", None))
    return out + ("\n" + err if err else "")


def invoke_opencode(
    repo: pathlib.Path,
    agent: str,
    prompt: str,
    cfg: dict[str, Any],
    state: dict[str, Any],
    label: str,
    proj: dict[str, Any] | None = None,
    tier: str | None = None,
) -> tuple[bool, str, str]:
    """Run OpenCode agent with fallback chain; proxy.py handles transient 429 retries.

    Per-role timeout precedence: <role>_timeout_sec > opencode_timeout_sec >
    documented per-role defaults (coder 900s, reviewer/orchestrator 300s).
    Repeated rate-limit/fail-fast output aborts the current model invocation
    early so the next fallback is tried promptly. When every candidate model
    fails with a rate-limit error, wait (stop-aware) until the earliest model
    cooldown expires (capped by ``rate_limit_wait_max_sec``) and retry the
    chain, up to ``rate_limit_retries`` times.
    """
    role = agent_role(agent)
    timeout = resolve_role_timeout_sec(cfg, role, proj)
    tier_norm = normalize_task_tier(tier)
    role_label = role or "default"
    max_retries = max(0, _cfg_int(cfg, "rate_limit_retries", 3))
    wait_cap = float(max(1, _cfg_int(cfg, "rate_limit_wait_max_sec", 900)))
    abort_hits = max(
        0, _cfg_int(cfg, "early_abort_rate_limit_hits", _EARLY_ABORT_RATE_LIMIT_HITS)
    )
    early_abort_fn = (
        (lambda text: should_abort_rate_limited_output(text, abort_hits))
        if abort_hits > 0
        else None
    )

    last_out = ""
    models: list[str] = []
    wait_round = 0
    while True:
        sync_proxy_model_cooldowns(
            cfg,
            state,
            _candidate_models(cfg, role=role, proj=proj, tier=tier_norm),
        )
        models = pick_models(cfg, state, role=role, proj=proj, tier=tier_norm)
        # Empty chain: wait-and-retry only when candidate models are cooling
        # down from 429s. Quota or daily-cap exhaustion must not enter a 429
        # wait loop.
        rate_limited = False
        if not models:
            candidates = _candidate_models(cfg, role=role, proj=proj, tier=tier_norm)
            if _earliest_cooldown_wait_sec(state, candidates) > 0:
                last_out = "429 rate-limit: no available models (all candidate models cooling down)"
                rate_limited = True
            else:
                last_out = "no available models (quota-exhausted or daily cap reached)"
        fatal = False
        for model in models:
            record_model_call(state, model)
            cmd = [OPENCODE_BIN, "run"]
            if bool(cfg.get("opencode_standalone", False)):
                cmd.append("--standalone")
            cmd.extend([
                "--auto",
                "--archived",
                "--agent",
                agent,
                "-m",
                model,
                "--title",
                label,
                prompt,
            ])
            log(f"[{repo.name}] invoking {agent} (role={role_label}, model={model}, timeout={timeout}s) for {label}")
            try:
                proc = run_cmd(cmd, repo, timeout, early_abort=early_abort_fn)
                early_aborted = bool(getattr(proc, "early_aborted", False))
                output = (proc.stdout or "") + ("\n" + proc.stderr if proc.stderr else "")
                last_out = output
                rc_text = "early_abort" if early_aborted else str(proc.returncode)
                extra_lines = (
                    ("EARLY_ABORT: repeated rate-limit/fail-fast output",)
                    if early_aborted
                    else ()
                )
                _write_opencode_step_log(
                    repo,
                    label,
                    agent=agent,
                    role_label=role_label,
                    model=model,
                    rc=rc_text,
                    output=output,
                    extra_lines=extra_lines,
                )

                if early_aborted:
                    rate_limited = True
                    cooldown_sec = _cfg_int(cfg, "fallback_cooldown_sec", 300)
                    record_model_cooldown(state, model, cooldown_sec)
                    log(
                        f"[{repo.name}] {agent} early-aborted on {model} after repeated "
                        f"rate-limit/fail-fast output; cooling down {cooldown_sec}s and trying next fallback"
                    )
                    continue

                if proc.returncode == 0 and output.strip():
                    return True, output, model

                lower = output.lower()
                if is_quota_error(output):
                    cooldown_sec = _cfg_int(cfg, "quota_cooldown_sec", 3600)
                    record_model_cooldown(state, model, cooldown_sec, field="model_quota_cooldowns")
                    log(
                        f"[{repo.name}] {agent} hit quota limit on {model}; "
                        f"marking quota-exhausted for {cooldown_sec}s (not a 429 cooldown)"
                    )
                elif is_context_length_error(output):
                    log(
                        f"[{repo.name}] {agent} hit context/size error on {model}; "
                        "not rate-limited, trying next fallback if available"
                    )
                elif is_rate_limit_error(output):
                    rate_limited = True
                    cooldown_sec = _cfg_int(cfg, "fallback_cooldown_sec", 300)
                    record_model_cooldown(state, model, cooldown_sec)
                    log(f"[{repo.name}] {agent} hit 429/rate-limit on {model}; cooling down {cooldown_sec}s")
                else:
                    log(f"[{repo.name}] {agent} failed (rc={proc.returncode}) on {model}; trying next fallback if available")
                if "401" in lower or "invalid api key" in lower or "unauthorized" in lower:
                    log(f"[{repo.name}] auth error detected on {model}")
            except subprocess.TimeoutExpired as exc:
                partial = _timeout_exception_output(exc)
                last_out = f"Timed out after {timeout}s on {model}" + (
                    f"\n{partial}" if partial.strip() else ""
                )
                _write_opencode_step_log(
                    repo,
                    label,
                    agent=agent,
                    role_label=role_label,
                    model=model,
                    rc="timeout",
                    output=partial or f"Timed out after {timeout}s on {model}",
                    extra_lines=(f"TIMEOUT_SEC: {timeout}",),
                )
                cooldown_sec = _cfg_int(cfg, "fallback_cooldown_sec", 300)
                record_model_cooldown(state, model, cooldown_sec)
                log(
                    f"[{repo.name}] TIMEOUT on {agent} ({model}) after {timeout}s; "
                    f"cooling down {cooldown_sec}s"
                )
            except OSError as exc:
                last_out = f"Failed to launch {OPENCODE_BIN}: {exc}"
                log(f"[{repo.name}] could not launch OpenCode ({OPENCODE_BIN}) for {agent}: {exc}")
                fatal = True
                break

        if fatal or not rate_limited or wait_round >= max_retries:
            break
        wait_sec = _earliest_cooldown_wait_sec(
            state, _candidate_models(cfg, role=role, proj=proj, tier=tier_norm)
        )
        wait_sec = min(max(wait_sec, 1.0), wait_cap)
        log(
            f"[{repo.name}] {agent} rate-limited on all available models; "
            f"waiting {wait_sec:.0f}s for earliest cooldown to expire "
            f"(retry {wait_round + 1}/{max_retries})"
        )
        if sleep_or_stop(wait_sec):
            log(f"[{repo.name}] {agent} graceful stop requested during rate-limit wait; aborting invocation")
            break
        wait_round += 1

    return False, last_out, (models[-1] if models else "")


def ask_orchestrator(
    repo: pathlib.Path,
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    pstate: dict[str, Any],
) -> tuple[bool, dict[str, Any] | None]:
    name = proj["name"]
    expected_branch = proj.get("branch", "staging")
    with _STATE_MEM_LOCK:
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
    ok, out, _ = invoke_opencode(
        repo, "ao-orchestrator", orch_prompt, cfg, state, "orchestrator", proj=proj
    )
    if not ok:
        return False, None
    return True, extract_json_object(out)


_STOP_SIGNALED = False
_STOP_EVENT = threading.Event()
_STOP_PIPE: tuple[int, int] | None = None
_STOP_PIPE_LOCK = threading.Lock()


def _get_stop_pipe() -> tuple[int, int]:
    global _STOP_PIPE
    with _STOP_PIPE_LOCK:
        if _STOP_PIPE is None:
            read_fd, write_fd = os.pipe()
            os.set_blocking(read_fd, False)
            os.set_blocking(write_fd, False)
            _STOP_PIPE = (read_fd, write_fd)
        return _STOP_PIPE


def _drain_fd(fd: int) -> None:
    while True:
        try:
            if not os.read(fd, 256):
                return
        except (BlockingIOError, OSError):
            return


def _handle_stop_signal(_signum: int, _frame: Any) -> None:
    global _STOP_SIGNALED
    _STOP_SIGNALED = True
    _STOP_EVENT.set()
    pipe = _STOP_PIPE
    if pipe is not None:
        try:
            os.write(pipe[1], b"\0")
        except OSError:
            pass


def stop_requested() -> bool:
    return _STOP_SIGNALED or _STOP_EVENT.is_set() or STOP_SENTINEL.exists()


def sleep_or_stop(seconds: float, *, poll_sec: float = _STOP_POLL_SEC) -> bool:
    """Sleep up to ``seconds``, returning True promptly if a graceful stop was requested."""
    deadline = time.monotonic() + max(0.0, float(seconds))
    chunk = max(0.01, float(poll_sec))
    while True:
        if stop_requested():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if _STOP_EVENT.wait(timeout=min(remaining, chunk)):
            return True


def queue_watch_paths(projects: list[dict[str, Any]], cfg: dict[str, Any]) -> list[pathlib.Path]:
    """Return queue directories/files that can affect scheduling for the active projects."""
    queues_dir = pathlib.Path(cfg.get("queues_dir", str(QUEUES_DIR))).expanduser()
    paths: list[pathlib.Path] = [queues_dir]
    for proj in projects:
        if proj.get("tasks_file"):
            paths.append(pathlib.Path(proj["tasks_file"]).expanduser())
        elif proj.get("name"):
            paths.append(queues_dir / f"{proj['name']}.json")
            if proj.get("path"):
                paths.append(pathlib.Path(proj["path"]) / "tasks.json")
    deduped: list[pathlib.Path] = []
    seen: set[str] = set()
    for p in paths:
        key = str(p)
        if key not in seen:
            seen.add(key)
            deduped.append(p)
    return deduped


def queue_snapshot(paths: list[pathlib.Path]) -> tuple[tuple[str, int, int], ...]:
    """Return a lightweight (path, mtime_ns, size) snapshot of watched queue locations."""
    entries: dict[str, tuple[int, int]] = {}
    for path in paths:
        try:
            if path.is_dir():
                for item in path.iterdir():
                    if item.suffix != ".json" or not item.is_file():
                        continue
                    try:
                        st = item.stat()
                    except OSError:
                        continue
                    entries[str(item)] = (st.st_mtime_ns, st.st_size)
            else:
                try:
                    st = path.stat()
                except FileNotFoundError:
                    entries[str(path)] = (-1, -1)
                except OSError:
                    continue
                else:
                    if path.is_file():
                        entries[str(path)] = (st.st_mtime_ns, st.st_size)
        except OSError:
            continue
    return tuple(sorted((name, mtime, size) for name, (mtime, size) in entries.items()))


def _watch_roots(paths: list[pathlib.Path]) -> list[pathlib.Path]:
    roots: set[pathlib.Path] = set()
    for path in paths:
        target = path if path.is_dir() else path.parent
        while not target.is_dir() and target != target.parent:
            target = target.parent
        if target.is_dir():
            roots.add(target)
    return sorted(roots)


_IDLE_PASS_OUTCOMES = frozenset({"idle", "skip"})


def pass_is_all_idle(outcomes: list[str]) -> bool:
    """True when every outcome in the pass is idle/skip."""
    return all(o in _IDLE_PASS_OUTCOMES for o in outcomes)


def select_pass_wait_sec(outcomes: list[str], cfg: dict[str, Any]) -> int:
    """Choose the post-pass wait: long idle queue-watch vs short retry backoff.

    Only all-idle/skip passes use ``pause_when_idle_sec``. Passes containing
    ``retry_later``/``error`` retry after a short backoff: ``retry_backoff_sec``
    when configured, else ``pause_between_tasks_sec``, capped by
    ``retry_backoff_max_sec`` (and clamped >= 1s).
    """
    if pass_is_all_idle(outcomes):
        return max(60, _cfg_int(cfg, "pause_when_idle_sec", 300))
    if cfg.get("retry_backoff_sec") is not None:
        backoff = _cfg_int(cfg, "retry_backoff_sec", 15)
    else:
        backoff = _cfg_int(cfg, "pause_between_tasks_sec", 15)
    cap = max(1, _cfg_int(cfg, "retry_backoff_max_sec", 300))
    return max(1, min(backoff, cap))


def wait_for_queue_or_stop(
    wait_sec: int,
    watch_paths: pathlib.Path | list[pathlib.Path] | None,
    watch_queues: bool = True,
) -> bool:
    """Sleep up to wait_sec, waking promptly on stop signal/sentinel or queue edits.

    Uses stdlib kqueue on macOS/BSD when available; falls back to short-interval
    Event.wait polling on Linux/other platforms.
    Returns True if a stop was requested, False on queue change or timeout.
    """
    if watch_paths is None:
        paths: list[pathlib.Path] = []
    elif isinstance(watch_paths, (str, pathlib.Path)):
        paths = [pathlib.Path(watch_paths)]
    else:
        paths = [pathlib.Path(p) for p in watch_paths]
    deadline = time.monotonic() + max(1, wait_sec)
    baseline = queue_snapshot(paths) if watch_queues else ()

    if watch_queues and hasattr(select, "kqueue"):
        fds: list[int] = []
        kq = None
        try:
            watch_dirs = _watch_roots(paths + [STATE_PATH])
            evtonly = getattr(os, "O_EVTONLY", os.O_RDONLY)
            kq = select.kqueue()
            events: list[select.kevent] = []
            flags = select.KQ_EV_ADD | select.KQ_EV_ENABLE | select.KQ_EV_CLEAR
            fflags = (
                select.KQ_NOTE_WRITE
                | select.KQ_NOTE_EXTEND
                | select.KQ_NOTE_RENAME
                | select.KQ_NOTE_DELETE
                | select.KQ_NOTE_ATTRIB
            )
            for d in watch_dirs:
                fd = os.open(str(d), evtonly)
                fds.append(fd)
                events.append(select.kevent(fd, filter=select.KQ_FILTER_VNODE, flags=flags, fflags=fflags))
            kq.control(events, 0, 0)
            if stop_requested():
                return True
            if queue_snapshot(paths) != baseline:
                return False

            # Do NOT register the shared stop pipe with kqueue: multiple worker
            # threads waiting concurrently would race to read/drain it and could
            # swallow another waiter's wakeup. Poll the stop state instead.
            while True:
                if stop_requested():
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                try:
                    kq.control(None, 8, min(remaining, _STOP_POLL_SEC))
                except InterruptedError:
                    continue
                if stop_requested():
                    return True
                if queue_snapshot(paths) != baseline:
                    return False
        except OSError:
            pass
        finally:
            for fd in fds:
                try:
                    os.close(fd)
                except OSError:
                    pass
            if kq is not None:
                kq.close()

    while True:
        if stop_requested():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if _STOP_EVENT.wait(timeout=min(remaining, _FALLBACK_POLL_SEC)):
            return True
        if stop_requested():
            return True
        if watch_queues and queue_snapshot(paths) != baseline:
            return False


def stash_worktree_changes(repo: pathlib.Path, task_id: str, prefix: str = "blocked") -> None:
    stamp = dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    name = f"{repo.name}-{prefix}-{task_id}-{stamp}.patch" if prefix != "blocked" else f"{repo.name}-blocked-{task_id}.patch"
    patch_file = LOGS_DIR / name
    patch_note = f"patch saved at {patch_file.name}"
    try:
        diff = run_cmd(["git", "diff"], repo, 30).stdout
        if diff:
            LOGS_DIR.mkdir(parents=True, exist_ok=True)
            patch_file.write_text(diff, encoding="utf-8")
    except Exception as exc:
        patch_note = f"patch save failed: {type(exc).__name__}: {exc}"
    r = run_cmd(["git", "stash", "push", "-u", "-m", f"ao-{prefix}-{task_id}"], repo, 30)
    log(f"[{repo.name}] stashed {prefix} changes for {task_id} (rc={r.returncode}); {patch_note}")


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
        run_cmd(["git", "clean", "-fd"], repo, 30)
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
        with _STATE_MEM_LOCK:
            pstate = state.setdefault("projects", {}).setdefault(
                name, {"completed": [], "blocked": [], "last_run": None, "last_status": "idle"}
            )
            completed_ids = {t.get("task_id") for t in pstate.get("completed", [])}
            blocked_ids = {t.get("task_id") for t in pstate.get("blocked", [])}

        # 1. Recover any orphaned in_progress queue items
        qpath = resolve_queue_path(proj, cfg)
        if qpath.exists():
            try:
                with queue_lock(qpath):
                    items, wrapper = load_queue_document(qpath)
                    q_changed = False
                    for idx, raw in enumerate(items):
                        nt = dict(raw) if isinstance(raw, dict) else {}
                        nt.update(normalize_task(raw, proj))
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
                        save_queue(qpath, items, wrapper)
            except Exception as exc:
                log(f"[{name}] RECOVERY WARNING: failed to inspect queue {qpath}: {exc}")

        # 2. Recover orphaned active_task, stash its WIP, and restore default branch
        with _STATE_MEM_LOCK:
            active = pstate.get("active_task")
            branch_marker = pstate.get("branch_switch")
        marker_branch = (
            str(branch_marker.get("branch") or "").strip()
            if isinstance(branch_marker, dict)
            else ""
        )
        if active:
            tid = slugify_task_id(str(active.get("task_id", "task")))
            active_branch = str(active.get("branch") or marker_branch or expected_branch).strip()
            if repo.exists():
                current_branch = git_branch(repo)
                dirty = git_is_dirty(repo)
                stashed = False
                if not allow_dirty and current_branch == active_branch and dirty:
                    stash_worktree_changes(repo, tid, prefix="interrupted")
                    stashed = True
                    dirty = git_is_dirty(repo)
                    log(
                        f"[{name}] RECOVERY: stashed interrupted WIP for '{tid}' "
                        f"on branch '{current_branch}'."
                    )
                if dirty:
                    log(
                        f"[{name}] RECOVERY WARNING: worktree is dirty on branch "
                        f"'{current_branch}' (active_task '{tid}'); leaving changes untouched. "
                        "Resolve or stash them before the next cycle."
                    )
                elif is_recoverable_task_branch(current_branch, expected_branch):
                    restore_default_branch(repo, expected_branch, name)
                log(
                    f"[{name}] RECOVERY: cleared orphaned active_task '{tid}' "
                    f"({'stashed WIP' if stashed else 'worktree clean or skipped'})."
                )
            else:
                log(f"[{name}] RECOVERY: cleared orphaned active_task '{tid}' (repo missing).")
            with _STATE_MEM_LOCK:
                pstate["active_task"] = None
                pstate["last_status"] = f"recovered:{tid}"
            changed = True
        elif repo.exists():
            current_branch = git_branch(repo)
            if git_is_dirty(repo):
                log(
                    f"[{name}] RECOVERY WARNING: worktree is dirty on branch "
                    f"'{current_branch}' with no active_task; leaving changes untouched. "
                    "Commit or stash them (or rerun with --allow-dirty) before the next cycle."
                )
            elif is_recoverable_task_branch(current_branch, expected_branch):
                restore_default_branch(repo, expected_branch, name)
                log(
                    f"[{name}] RECOVERY: restored default branch '{expected_branch}' "
                    f"from clean task branch '{current_branch}' (no active_task)."
                )

        if repo.exists() and git_branch(repo) == expected_branch:
            with _STATE_MEM_LOCK:
                marker_cleared = pstate.pop("branch_switch", None) is not None
            if marker_cleared:
                changed = True

    if changed:
        save_state(state)


def _cleanup_failed_cycle(
    proj: dict[str, Any],
    state: dict[str, Any],
    cycle_ctx: dict[str, Any],
    exc: BaseException,
    allow_dirty: bool,
) -> None:
    """Best-effort cleanup after an unhandled exception inside a project cycle.

    Every step is isolated so one cleanup failure (for example a read-only
    logs directory) still lets the remaining steps restore a safe state.
    """
    name = proj["name"]
    repo = pathlib.Path(proj["path"])
    expected_branch = proj.get("branch", "staging")
    task_id = str(
        cycle_ctx.get("task_id")
        or cycle_ctx.get("history_task_id")
        or cycle_ctx.get("queue_task_id")
        or ""
    )

    def _safe_log(message: str) -> None:
        try:
            log(message)
        except Exception:
            pass

    error_text = f"unhandled_exception: {type(exc).__name__}: {exc}"
    _safe_log(f"[{name}] UNHANDLED ERROR during task '{task_id or '?'}': {type(exc).__name__}: {exc}")

    pstate_ctx = cycle_ctx.get("pstate")
    has_task_context = bool(
        cycle_ctx.get("claimed")
        or cycle_ctx.get("active_task_set")
        or (isinstance(pstate_ctx, dict) and pstate_ctx.get("active_task"))
    )

    if repo.exists():
        try:
            dirty = git_is_dirty(repo)
            started_dirty = bool(cycle_ctx.get("started_dirty"))
            if dirty and (not allow_dirty or not started_dirty):
                stash_worktree_changes(repo, task_id or "task", prefix="interrupted")
        except Exception as cleanup_exc:
            _safe_log(
                f"[{name}] CLEANUP WARNING: failed to stash dirty worktree for "
                f"'{task_id or '?'}': {type(cleanup_exc).__name__}: {cleanup_exc}"
            )

        try:
            current_branch = git_branch(repo)
            if current_branch != expected_branch and is_recoverable_task_branch(
                current_branch, expected_branch
            ):
                restore_default_branch(repo, expected_branch, name)
            if git_branch(repo) == expected_branch:
                pstate_for_marker = cycle_ctx.get("pstate")
                if isinstance(pstate_for_marker, dict):
                    with _STATE_MEM_LOCK:
                        cycle_ctx["branch_marker_cleared"] = (
                            pstate_for_marker.pop("branch_switch", None) is not None
                        )
        except Exception as cleanup_exc:
            _safe_log(
                f"[{name}] CLEANUP WARNING: failed to restore default branch "
                f"'{expected_branch}': {type(cleanup_exc).__name__}: {cleanup_exc}"
            )

    qpath = cycle_ctx.get("qpath")
    queue_task_id = cycle_ctx.get("queue_task_id")
    if (
        has_task_context
        and isinstance(qpath, pathlib.Path)
        and queue_task_id
        and cycle_ctx.get("claimed")
    ):
        try:
            update_queue_item_status(
                qpath,
                str(queue_task_id),
                proj,
                "pending",
                {
                    "last_error": error_text[:300],
                    "branch": cycle_ctx.get("target_branch") or expected_branch,
                },
            )
        except Exception as cleanup_exc:
            _safe_log(
                f"[{name}] CLEANUP WARNING: failed to reset queue task "
                f"'{queue_task_id}' to pending: {type(cleanup_exc).__name__}: {cleanup_exc}"
            )

    pstate = cycle_ctx.get("pstate")
    if has_task_context and isinstance(pstate, dict):
        with _STATE_MEM_LOCK:
            pstate["active_task"] = None
            pstate["last_status"] = (
                f"unhandled_error:{task_id}" if task_id else "unhandled_error"
            )
            pstate["last_error"] = error_text[:500]
        try:
            save_state(state, project_name=name)
        except Exception as cleanup_exc:
            _safe_log(
                f"[{name}] CLEANUP WARNING: failed to save state after unhandled error: "
                f"{type(cleanup_exc).__name__}: {cleanup_exc}"
            )
        try:
            append_run_history(
                {
                    "timestamp": now_iso(),
                    "project": name,
                    "task_id": task_id,
                    "source": str(cycle_ctx.get("history_source") or "roadmap"),
                    "branch": str(
                        cycle_ctx.get("target_branch")
                        or cycle_ctx.get("history_branch")
                        or expected_branch
                    ),
                    "outcome": "retry_later",
                    "rounds": int(cycle_ctx.get("history_rounds") or 0),
                    "duration_sec": round(
                        time.monotonic() - float(cycle_ctx.get("cycle_start") or time.monotonic()),
                        3,
                    ),
                    "models_used": list(cycle_ctx.get("history_models") or []),
                    "error": error_text[:500],
                    "commit_msg": "",
                    "pushed": False,
                }
            )
        except Exception as cleanup_exc:
            _safe_log(
                f"[{name}] CLEANUP WARNING: failed to append history after unhandled error: "
                f"{type(cleanup_exc).__name__}: {cleanup_exc}"
            )


def run_project_cycle(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    dry_run: bool,
    no_push: bool,
    allow_dirty: bool,
    force_orchestrator: bool = False,
) -> str:
    """Run one project cycle, cleaning up state/repo if it fails unexpectedly."""
    cycle_ctx: dict[str, Any] = {
        "pstate": None,
        "qpath": None,
        "queue_task_id": None,
        "claimed": False,
        "active_task_set": False,
        "task_id": "",
        "target_branch": "",
        "switched_branch": False,
        "started_dirty": False,
        "history_source": "roadmap",
        "history_branch": proj.get("branch", "staging"),
        "history_rounds": 0,
        "history_models": [],
        "cycle_start": time.monotonic(),
    }
    try:
        return _run_project_cycle_impl(
            proj,
            cfg,
            state,
            dry_run,
            no_push,
            allow_dirty,
            force_orchestrator,
            cycle_ctx,
        )
    except Exception as exc:
        try:
            _cleanup_failed_cycle(proj, state, cycle_ctx, exc, allow_dirty)
        except Exception as cleanup_exc:
            try:
                log(
                    f"[{proj.get('name', '?')}] CLEANUP ERROR: "
                    f"{type(cleanup_exc).__name__}: {cleanup_exc}"
                )
            except Exception:
                pass
        return "error"


def _run_project_cycle_impl(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    dry_run: bool,
    no_push: bool,
    allow_dirty: bool,
    force_orchestrator: bool,
    cycle_ctx: dict[str, Any],
) -> str:
    name = proj["name"]
    repo = pathlib.Path(proj["path"])
    expected_branch = proj.get("branch", "staging")
    pstate = _get_project_state(state, name)
    cycle_ctx["pstate"] = pstate

    cycle_start = float(cycle_ctx.get("cycle_start") or time.monotonic())
    cycle_ctx["cycle_start"] = cycle_start
    history_task_id = ""
    history_source = "roadmap"
    history_branch = expected_branch
    history_rounds = 0
    history_models = cycle_ctx.setdefault("history_models", [])

    def remember_history_model(model: Any) -> None:
        if isinstance(model, str) and model and model not in history_models:
            history_models.append(model)

    def record_history(
        outcome: str,
        *,
        error: str = "",
        commit_msg: str = "",
        pushed: bool = False,
    ) -> None:
        entry = {
            "timestamp": now_iso(),
            "project": name,
            "task_id": history_task_id,
            "source": history_source,
            "branch": history_branch,
            "outcome": outcome,
            "rounds": history_rounds,
            "duration_sec": round(time.monotonic() - cycle_start, 3),
            "models_used": list(history_models),
            "error": error,
            "commit_msg": commit_msg,
            "pushed": pushed,
        }
        cycle_ctx["history_task_id"] = history_task_id
        cycle_ctx["history_source"] = history_source
        cycle_ctx["history_branch"] = history_branch
        cycle_ctx["history_rounds"] = history_rounds
        cycle_ctx["last_history_outcome"] = outcome
        try:
            append_run_history(entry)
        except Exception as exc:
            log(f"[{name}] WARNING: failed to append run history: {exc}")

    if not repo.exists():
        status = "missing_path"
        if not dry_run:
            if _record_skip_status(pstate, name, status):
                save_state(state, project_name=name)
                log(f"[{name}] SKIP: path does not exist: {repo}")
        elif dry_run:
            log(f"[{name}] SKIP: path does not exist: {repo}")
        return "skip"

    branch = git_branch(repo)
    if branch != expected_branch:
        status = f"wrong_branch:{branch}"
        if not dry_run:
            if _record_skip_status(pstate, name, status):
                save_state(state, project_name=name)
                log(f"[{name}] SKIP: on branch '{branch}', expected '{expected_branch}'")
        elif dry_run:
            log(f"[{name}] SKIP: on branch '{branch}', expected '{expected_branch}'")
        return "skip"

    dirty_at_start = git_is_dirty(repo)
    cycle_ctx["started_dirty"] = dirty_at_start
    if not allow_dirty and dirty_at_start:
        status = "dirty_worktree"
        if not dry_run:
            if _record_skip_status(pstate, name, status):
                save_state(state, project_name=name)
                log(f"[{name}] SKIP: working tree is dirty (commit/stash WIP first or pass --allow-dirty)")
        elif dry_run:
            log(f"[{name}] SKIP: working tree is dirty (commit/stash WIP first or pass --allow-dirty)")
        return "skip"

    if not dry_run:
        with _STATE_MEM_LOCK:
            pstate["last_run"] = now_iso()

    qpath = resolve_queue_path(proj, cfg)
    cycle_ctx["qpath"] = qpath
    queued = pop_next_queued_task(qpath, proj, pstate, claim=not dry_run)
    if queued and not dry_run and queued[1].get("status") == "in_progress":
        cycle_ctx["claimed"] = True
        cycle_ctx["queue_task_id"] = str(queued[1].get("task_id") or "")
        cycle_ctx["task_id"] = slugify_task_id(cycle_ctx["queue_task_id"] or "task")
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
    queue_task_id: str | None = None
    source = "roadmap"
    state_pending_plan: dict[str, Any] | None = None

    def _select_state_push_pending() -> tuple[bool, dict[str, Any] | None]:
        """Return (waiting_for_backoff, plan) for the oldest state-level push-pending task."""
        with _STATE_MEM_LOCK:
            pending_map = pstate.get("push_pending")
            pending_entries = (
                [(tid, mk) for tid, mk in pending_map.items() if isinstance(mk, dict)]
                if isinstance(pending_map, dict)
                else []
            )
        if not pending_entries:
            return False, None
        pending_tid, pending_marker = pending_entries[0]
        due, due_raw = push_pending_is_due(pending_marker)
        log_key = f"push_pending_wait:{name}:{pending_tid}"
        if not due:
            if _LAST_LOGGED_SKIP.get(log_key) != due_raw:
                _LAST_LOGGED_SKIP[log_key] = due_raw
                log(
                    f"[{name}] PUSH PENDING task '{pending_tid}': waiting until "
                    f"{due_raw or 'retry window'} before retrying push "
                    f"(attempt {pending_marker.get('attempts', '?')})"
                )
            return True, None
        _LAST_LOGGED_SKIP.pop(log_key, None)
        pending_plan = normalize_task(
            {
                "task_id": pending_tid,
                "title": pending_marker.get("title") or pending_tid,
                "instructions": pending_marker.get("instructions") or "",
                "acceptance_criteria": pending_marker.get("acceptance_criteria") or [],
                "files_to_check": pending_marker.get("files_to_check") or [],
                "branch": pending_marker.get("branch") or expected_branch,
                "base_branch": pending_marker.get("base_branch") or expected_branch,
                "test_cmd": pending_marker.get("test_cmd") or "",
                "status": "pending",
                "push_pending": pending_marker,
            },
            proj,
        )
        return False, pending_plan

    if queued:
        _, plan, _ = queued
        queue_task_id = str(plan.get("task_id") or "")
        source = "queue"
        history_source = "queue"
        cycle_ctx["queue_task_id"] = queue_task_id
        cycle_ctx["history_source"] = "queue"
        cycle_ctx["task_id"] = slugify_task_id(queue_task_id or "task")
        queued_marker = plan.get("push_pending") if isinstance(plan.get("push_pending"), dict) else None
        if queued_marker is not None:
            due, due_raw = push_pending_is_due(queued_marker)
            log_key = f"push_pending_wait:{name}:{plan['task_id']}"
            if not due:
                if _LAST_LOGGED_SKIP.get(log_key) != due_raw:
                    _LAST_LOGGED_SKIP[log_key] = due_raw
                    log(
                        f"[{name}] PUSH PENDING task '{plan['task_id']}': waiting until "
                        f"{due_raw or 'retry window'} before retrying push "
                        f"(attempt {queued_marker.get('attempts', '?')})"
                    )
                return "retry_later"
            _LAST_LOGGED_SKIP.pop(log_key, None)
        log(f"[{name}] POPPED FIFO task from {qpath.name}: {plan['task_id']}: {plan['title']}")
        # pop_next_queued_task(claim=True) already atomically marked it in_progress
        # under the queue lock and keyed by task_id.
        # Clear any prior idle_none state since new queued work arrived
        with _STATE_MEM_LOCK:
            pstate.pop("idle_head", None)
            pstate.pop("idle_docs_sig", None)
            pstate.pop("idle_since", None)
    elif queue_only:
        waiting, state_pending_plan = _select_state_push_pending()
        if waiting:
            return "retry_later"
        if state_pending_plan is None:
            with _STATE_MEM_LOCK:
                already_empty = pstate.get("last_status") == "idle_queue_empty"
                if not already_empty:
                    pstate["last_status"] = "idle_queue_empty"
            if not already_empty:
                save_state(state, project_name=name)
                log(f"[{name}] IDLE (queue-only mode; {qpath.name} has no pending tasks; run discover.py to find more).")
            return "idle"
    else:
        waiting, state_pending_plan = _select_state_push_pending()
        if waiting:
            return "retry_later"
        if state_pending_plan is None:
            if not force_orchestrator:
                idle_skip, idle_reason = should_skip_idle_orchestrator(repo, pstate, cfg)
                if idle_skip:
                    log(f"[{name}] IDLE skip ({idle_reason}); add a task to {qpath.name} or commit to wake.")
                    return "idle"

            ok, plan = ask_orchestrator(repo, proj, cfg, state, pstate)
            if not ok:
                with _STATE_MEM_LOCK:
                    pstate["last_status"] = "orchestrator_failed"
                save_state(state, project_name=name)
                record_history("retry_later", error="orchestrator_failed")
                return "retry_later"

            if not plan:
                log(f"[{name}] orchestrator did not return valid JSON; saving raw output and retrying later")
                with _STATE_MEM_LOCK:
                    pstate["last_status"] = "orchestrator_bad_json"
                save_state(state, project_name=name)
                record_history("retry_later", error="orchestrator_bad_json")
                return "retry_later"

            if plan.get("action") == "NONE":
                log(f"[{name}] no pending task: {plan.get('reason', '')}")
                idle_head = git_head(repo)
                idle_docs_sig = planning_docs_signature(repo)
                idle_since = now_iso()
                with _STATE_MEM_LOCK:
                    pstate["last_status"] = "idle_none"
                    pstate["idle_head"] = idle_head
                    pstate["idle_docs_sig"] = idle_docs_sig
                    pstate["idle_since"] = idle_since
                save_state(state, project_name=name)
                return "idle"

            with _STATE_MEM_LOCK:
                pstate.pop("idle_head", None)
                pstate.pop("idle_docs_sig", None)
                pstate.pop("idle_since", None)

    if state_pending_plan is not None:
        plan = state_pending_plan
        source = "push_pending"
        history_source = source
        cycle_ctx["history_source"] = "push_pending"
        log(
            f"[{name}] RETRYING PUSH task '{plan['task_id']}' on branch "
            f"'{plan.get('branch') or expected_branch}' without invoking ao-coder"
        )

    task_id = slugify_task_id(str(plan.get("task_id", "task")))
    title = str(plan.get("title", task_id))
    test_cmd = str(plan.get("test_cmd") or proj.get("test_cmd") or "").strip()
    target_branch = str(plan.get("branch") or expected_branch).strip()
    base_branch = str(plan.get("base_branch") or expected_branch).strip()
    push_pending_marker = (
        plan.get("push_pending") if isinstance(plan.get("push_pending"), dict) else None
    )
    if push_pending_marker is not None:
        marker_branch = str(push_pending_marker.get("branch") or "").strip()
        if marker_branch:
            target_branch = marker_branch
        marker_base = str(push_pending_marker.get("base_branch") or "").strip()
        if marker_base:
            base_branch = marker_base
    history_task_id = task_id
    history_branch = target_branch
    cycle_ctx["task_id"] = task_id
    cycle_ctx["history_task_id"] = task_id
    cycle_ctx["history_branch"] = target_branch
    cycle_ctx["target_branch"] = target_branch
    switched_branch = False

    valid_br, br_err = validate_task_branch(target_branch, expected_branch)
    if not valid_br:
        log(f"[{name}] BLOCKED task {task_id}: {br_err}")
        with _STATE_MEM_LOCK:
            pstate["blocked"].append(
                {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "last_error": br_err, "issues": [br_err]}
            )
            pstate["last_status"] = f"blocked:{task_id}"
            _clear_state_push_pending(pstate, task_id)
        if queue_task_id is not None:
            update_queue_item_status(
                qpath, queue_task_id, proj, "blocked",
                {"last_error": br_err, "branch": target_branch, "push_pending": None},
            )
        save_state(state, project_name=name)
        record_history("blocked", error=br_err)
        return "blocked"

    if target_branch != branch:
        with _STATE_MEM_LOCK:
            pstate["branch_switch"] = {
                "branch": target_branch,
                "base_branch": base_branch,
                "task_id": task_id,
                "recorded_at": now_iso(),
            }
        save_state(state, project_name=name)
        ok_br, switched_branch, co_err = ensure_task_branch(repo, target_branch, base_branch)
        if not ok_br:
            with _STATE_MEM_LOCK:
                pstate.pop("branch_switch", None)
            log(f"[{name}] BLOCKED task {task_id}: failed to checkout branch '{target_branch}': {co_err}")
            with _STATE_MEM_LOCK:
                pstate["blocked"].append(
                    {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "last_error": co_err, "issues": [co_err]}
                )
                pstate["last_status"] = f"blocked:{task_id}"
                _clear_state_push_pending(pstate, task_id)
            if queue_task_id is not None:
                update_queue_item_status(
                    qpath, queue_task_id, proj, "blocked",
                    {"last_error": co_err, "branch": target_branch, "push_pending": None},
                )
            save_state(state, project_name=name)
            record_history("blocked", error=co_err)
            return "blocked"
        cycle_ctx["switched_branch"] = bool(switched_branch)
        log(f"[{name}] switched to task branch '{target_branch}' (base '{base_branch}')")

    max_rounds = max(1, _cfg_int(cfg, "max_review_rounds", 3))
    review_issues: list[str] = []
    acceptance_criteria = _to_str_list(plan.get("acceptance_criteria"))
    files_to_check = _to_str_list(plan.get("files_to_check"))

    if push_pending_marker is not None:
        attempts_now = int(push_pending_marker.get("attempts", 1) or 1)
        retry_cfg_preview = resolve_push_retry_config(plan, proj, cfg)
        log(
            f"[{name}] PUSH PENDING retry ({source}) {task_id} on branch '{target_branch}' "
            f"(attempt {attempts_now + 1}/{retry_cfg_preview['max_attempts']}): {title}"
        )
    else:
        log(f"[{name}] SELECTED TASK ({source}) {task_id} on branch '{target_branch}': {title}")
    with _STATE_MEM_LOCK:
        pstate["active_task"] = {
            "task_id": task_id,
            "title": title,
            "source": source,
            "branch": target_branch,
            "started_at": now_iso(),
            "round": 0,
        }
        pstate["last_status"] = (
            f"push_pending_retry:{task_id}" if push_pending_marker is not None else f"coding:{task_id}"
        )
        cycle_ctx["active_task_set"] = True
    save_state(state, project_name=name)

    def restore_default_branch_if_switched() -> None:
        if switched_branch:
            restore_default_branch(repo, expected_branch, name)
        if git_branch(repo) == expected_branch:
            with _STATE_MEM_LOCK:
                had_marker = pstate.pop("branch_switch", None) is not None
            if had_marker:
                save_state(state, project_name=name)

    restored_from_stash = (
        restore_task_stash(repo, task_id, name)
        if not allow_dirty and push_pending_marker is None
        else False
    )

    def block_after_push(commit_msg: str, pr_url: str, ci_status: str, issues: list[str]) -> str:
        if not allow_dirty and git_is_dirty(repo):
            stash_blocked_changes(repo, task_id)
        last_error = "; ".join(issues)[:300] if issues else "blocked"
        extra: dict[str, Any] = {
            "branch": target_branch,
            "commit_msg": commit_msg,
            "pushed": True,
            "pr_url": pr_url,
            "ci_status": ci_status,
            "last_error": last_error,
            "issues": issues,
        }
        with _STATE_MEM_LOCK:
            pstate["blocked"].append(
                {
                    "task_id": task_id,
                    "title": title,
                    "source": source,
                    "at": now_iso(),
                    **extra,
                }
            )
            pstate["active_task"] = None
            pstate["last_status"] = f"blocked:{task_id}"
            _clear_state_push_pending(pstate, task_id)
        if queue_task_id is not None:
            update_queue_item_status(
                qpath, queue_task_id, proj, "blocked", {**extra, "push_pending": None}
            )
        save_state(state, project_name=name)
        record_history("blocked", error="; ".join(issues)[:500])
        restore_default_branch_if_switched()
        return "blocked"

    def block_after_guard_failure(
        *,
        commit_msg: str,
        failure_kind: str,
        output: str,
        issues: list[str],
        round_no: int,
        extra_meta: dict[str, Any] | None = None,
    ) -> str:
        clean_output = format_git_guard_output(output)
        if not allow_dirty and git_is_dirty(repo):
            stash_blocked_changes(repo, task_id)
        meta: dict[str, Any] = {
            "branch": target_branch,
            "commit_msg": commit_msg,
            "pushed": False,
            "last_error": "git_push_failed",
            "guard_failure": failure_kind,
            "issues": issues,
            "round": round_no,
        }
        if extra_meta:
            for key, value in extra_meta.items():
                if value is not None:
                    meta[key] = value
        if clean_output:
            meta["guard_output"] = clean_output
        with _STATE_MEM_LOCK:
            pstate["blocked"].append(
                {
                    "task_id": task_id,
                    "title": title,
                    "source": source,
                    "at": now_iso(),
                    **meta,
                }
            )
            pstate["active_task"] = None
            pstate["last_status"] = f"git_push_failed:{task_id}"
            _clear_state_push_pending(pstate, task_id)
        if queue_task_id is not None:
            update_queue_item_status(
                qpath, queue_task_id, proj, "blocked", {**meta, "push_pending": None}
            )
        save_state(state, project_name=name)
        record_history("blocked", error="; ".join(issues)[:500], commit_msg=commit_msg, pushed=False)
        restore_default_branch_if_switched()
        return "blocked"

    def finish_after_push_success(
        *,
        commit_msg: str,
        round_no: int,
        allow_ci_rework: bool,
    ) -> tuple[str, list[str]]:
        pr_cfg = resolve_pr_ci_config(plan, proj, cfg)
        do_open_pr = bool(pr_cfg["open_pr"])
        do_wait_ci = do_open_pr and bool(pr_cfg["wait_for_ci"])
        pr_url = ""
        ci_status = ""
        pr_attempted = False
        if do_open_pr:
            if target_branch == base_branch or target_branch in PROTECTED_BRANCHES:
                log(
                    f"[{name}] PR skipped: branch '{target_branch}' is not eligible "
                    f"(base '{base_branch}')"
                )
            else:
                pr_attempted = True
                pr_title = clamp_commit_header(commit_msg, 72) or f"chore({name}): {title}"
                pr_body = (
                    f"Task: {task_id}\n\n{plan.get('instructions', '')}\n\n"
                    "Acceptance criteria:\n"
                    + ("\n".join(f"- {c}" for c in acceptance_criteria) or "- (none)")
                    + f"\n\nVerification: {test_cmd or '(none)'}\n"
                )
                ok_pr, pr_detail = ensure_pull_request(repo, target_branch, base_branch, pr_title, pr_body)
                if ok_pr:
                    pr_url = pr_detail
                    log(f"[{name}] PR ready for '{target_branch}': {pr_url}")
                else:
                    log(f"[{name}] WARNING: PR creation skipped/failed: {pr_detail}")
                if do_wait_ci:
                    ci_status, ci_detail = poll_pr_checks(
                        repo,
                        pr_url or target_branch,
                        int(pr_cfg["ci_timeout_sec"]),
                        int(pr_cfg["ci_poll_sec"]),
                    )
                    log(
                        f"[{name}] CI status for {pr_url or target_branch}: {ci_status}"
                        + (f" ({ci_detail})" if ci_detail else "")
                    )
                    if ci_status == "failed":
                        ci_issue = f"CI checks failed: {ci_detail}" if ci_detail else "CI checks failed"
                        if allow_ci_rework and round_no < max_rounds:
                            log(f"[{name}] CI FAILED on round {round_no}/{max_rounds}; feeding failure back to ao-coder")
                            return "ci_retry", [ci_issue]
                        return block_after_push(commit_msg, pr_url, ci_status, [ci_issue]), []
                    if ci_status == "timeout":
                        timeout_note = f"CI checks timed out after {pr_cfg['ci_timeout_sec']}s"
                        issue = f"{timeout_note}: {ci_detail}" if ci_detail else timeout_note
                        log(f"[{name}] CI TIMEOUT on round {round_no}/{max_rounds}; keeping PR for inspection: {pr_url}")
                        return block_after_push(commit_msg, pr_url, ci_status, [issue]), []
                    if ci_status == "stopped":
                        log(f"[{name}] CI wait interrupted by graceful stop; completing push record for {pr_url or target_branch}")

        completed_entry: dict[str, Any] = {
            "task_id": task_id,
            "title": title,
            "source": source,
            "branch": target_branch,
            "commit_msg": commit_msg,
            "at": now_iso(),
            "pushed": True,
        }
        if pr_attempted:
            completed_entry["pr_url"] = pr_url
        if pr_attempted and do_wait_ci:
            completed_entry["ci_status"] = ci_status
        with _STATE_MEM_LOCK:
            pstate["completed"].append(completed_entry)
            pstate["active_task"] = None
            pstate["last_status"] = f"pushed:{task_id}"
            _clear_state_push_pending(pstate, task_id)
        if queue_task_id is not None:
            done_extra: dict[str, Any] = {
                "branch": target_branch,
                "commit_msg": commit_msg,
                "pushed": True,
                "push_pending": None,
                "last_error": None,
                "commit": None,
            }
            if pr_attempted:
                done_extra["pr_url"] = pr_url
            if pr_attempted and do_wait_ci:
                done_extra["ci_status"] = ci_status
            update_queue_item_status(qpath, queue_task_id, proj, "done", done_extra)
        save_state(state, project_name=name)
        record_history("done", commit_msg=commit_msg, pushed=True)
        restore_default_branch_if_switched()
        return "done", []

    def store_push_pending(
        *,
        commit: str,
        commit_msg: str,
        error_detail: str,
        attempts: int,
        max_attempts: int,
        next_retry_at: str,
        guard_output: str = "",
    ) -> dict[str, Any]:
        marker: dict[str, Any] = {
            "task_id": task_id,
            "title": title,
            "source": source,
            "branch": target_branch,
            "base_branch": base_branch,
            "commit": commit,
            "commit_msg": commit_msg,
            "last_error": error_detail or "push_failed",
            "attempts": attempts,
            "max_attempts": max_attempts,
            "next_retry_at": next_retry_at,
            "recorded_at": now_iso(),
            "instructions": str(plan.get("instructions") or ""),
            "acceptance_criteria": list(acceptance_criteria),
            "files_to_check": list(files_to_check),
            "test_cmd": test_cmd,
        }
        if guard_output:
            marker["guard_output"] = guard_output
        queue_extra = {
            "branch": target_branch,
            "pushed": False,
            "last_error": error_detail or "push_failed",
            "commit": commit,
            "push_pending": marker,
        }
        with _STATE_MEM_LOCK:
            pstate["active_task"] = None
            pstate["last_status"] = f"push_pending:{task_id}"
            if queue_task_id is None:
                pending_map = pstate.get("push_pending")
                if not isinstance(pending_map, dict):
                    pending_map = {}
                    pstate["push_pending"] = pending_map
                pending_map[task_id] = marker
        if queue_task_id is not None:
            update_queue_item_status(qpath, queue_task_id, proj, "pending", queue_extra)
        save_state(state, project_name=name)
        return marker

    def enter_push_pending(
        *,
        commit_msg: str,
        structured: dict[str, Any],
        error_detail: str,
        guard_output: str,
        raw_output: str,
        round_no: int,
    ) -> str:
        head = git_head(repo)
        structured_commit = str(structured.get("commit") or "").strip()
        commit = structured_commit if structured_commit and git_commit_exists(repo, structured_commit) else ""
        if not commit:
            commit = head
        commit_ok = bool(commit) and git_commit_exists(repo, commit)
        clean = not git_is_dirty(repo)
        retry_cfg = resolve_push_retry_config(plan, proj, cfg)
        max_attempts = retry_cfg["max_attempts"]
        if not clean or not commit_ok or commit != head:
            issues = [
                "Push failed after the commit, but the worktree/commit state is not safe to retry "
                f"automatically (clean={clean}, head={head or 'none'}, commit={commit or 'none'}): "
                f"{error_detail or 'push failed'}"
            ]
            log(
                f"[{name}] git-guard push failed for task {task_id} and state is not retry-safe "
                f"(clean={clean}, head={head or 'none'}, commit={commit or 'none'})"
            )
            return block_after_guard_failure(
                commit_msg=commit_msg,
                failure_kind="push_retry_invalid",
                output=guard_output or raw_output or error_detail,
                issues=issues,
                round_no=round_no,
                extra_meta={"commit": commit, "branch": target_branch},
            )
        attempts = 1
        if attempts >= max_attempts:
            issues = [
                f"Push failed after committing {commit[:12]} on branch '{target_branch}' and "
                f"push_retry_max_attempts={max_attempts} disables automatic retries: "
                f"{error_detail or 'push failed'}. Inspect the repo and push manually or rerun the task."
            ]
            log(f"[{name}] git-guard push failed for task {task_id}; no retries allowed (max_attempts={max_attempts})")
            return block_after_guard_failure(
                commit_msg=commit_msg,
                failure_kind="push_retry_exhausted",
                output=guard_output or raw_output or error_detail,
                issues=issues,
                round_no=round_no,
                extra_meta={
                    "commit": commit,
                    "branch": target_branch,
                    "attempts": attempts,
                    "max_attempts": max_attempts,
                },
            )
        delay = push_retry_delay_sec(retry_cfg, attempts)
        next_retry_at = iso_after_seconds(delay)
        marker = store_push_pending(
            commit=commit,
            commit_msg=commit_msg,
            error_detail=error_detail,
            attempts=attempts,
            max_attempts=max_attempts,
            next_retry_at=next_retry_at,
            guard_output=guard_output,
        )
        log(
            f"[{name}] PUSH PENDING task {task_id}: commit {marker['commit'][:12]} kept locally on "
            f"'{target_branch}'; retry {attempts + 1}/{max_attempts} scheduled after {delay:.0f}s "
            f"(no ao-coder rerun): {error_detail or 'push failed'}"
        )
        record_history(
            "retry_later",
            error=("push_pending: " + (error_detail or "push failed"))[:500],
            commit_msg=commit_msg,
            pushed=False,
        )
        restore_default_branch_if_switched()
        return "retry_later"

    def block_push_pending(
        *,
        guard_failure: str,
        issues: list[str],
        commit: str,
        commit_msg: str,
        attempts: int,
        max_attempts: int,
        guard_output: str,
        raw_output: str,
        round_no: int,
    ) -> str:
        log(f"[{name}] PUSH PENDING BLOCKED task {task_id} ({guard_failure}): {issues[0]}")
        return block_after_guard_failure(
            commit_msg=commit_msg,
            failure_kind=guard_failure,
            output=guard_output or raw_output,
            issues=issues,
            round_no=round_no,
            extra_meta={
                "commit": commit,
                "branch": target_branch,
                "attempts": attempts,
                "max_attempts": max_attempts,
            },
        )

    def retry_push_without_coder() -> str:
        assert push_pending_marker is not None
        marker = dict(push_pending_marker)
        retry_cfg = resolve_push_retry_config(plan, proj, cfg)
        max_attempts = retry_cfg["max_attempts"]
        attempts = _resolve_opt_int(marker.get("attempts"), 1)
        if attempts < 1:
            attempts = 1
        commit = str(marker.get("commit") or "").strip()
        commit_msg = str(marker.get("commit_msg") or "").strip() or f"chore({name}): {title}"
        error_detail = _truncate_detail(str(marker.get("last_error") or "push failed"), 300)

        if attempts >= max_attempts:
            issues = [
                f"Push retry limit reached for task {task_id} on branch '{target_branch}' "
                f"(attempts={attempts}, max_attempts={max_attempts}, local commit {commit[:12] or 'unknown'}). "
                f"Last error: {error_detail}. Inspect {repo} and push manually or rerun the task."
            ]
            return block_push_pending(
                guard_failure="push_retry_exhausted",
                issues=issues,
                commit=commit,
                commit_msg=commit_msg,
                attempts=attempts,
                max_attempts=max_attempts,
                guard_output=format_git_guard_output(str(marker.get("guard_output") or "")),
                raw_output="",
                round_no=0,
            )

        head = git_head(repo)
        commit_ok = git_commit_exists(repo, commit)
        clean = not git_is_dirty(repo)
        current_branch = git_branch(repo)
        if not clean or not commit_ok or not commit or head != commit or current_branch != target_branch:
            issues = [
                f"Push-pending task {task_id} cannot be retried safely on branch '{target_branch}': "
                f"expected clean worktree with HEAD={commit or 'unknown'}, found clean={clean}, "
                f"branch='{current_branch}', head={head or 'none'}, commit_exists={commit_ok}. "
                "Resolve the repository state manually before requeuing."
            ]
            return block_push_pending(
                guard_failure="push_retry_invalid",
                issues=issues,
                commit=commit,
                commit_msg=commit_msg,
                attempts=attempts,
                max_attempts=max_attempts,
                guard_output=format_git_guard_output(str(marker.get("guard_output") or "")),
                raw_output="",
                round_no=0,
            )

        guard_timeout = resolve_git_guard_timeout(plan, proj, cfg)
        log(
            f"[{name}] retrying push for task {task_id} on branch '{target_branch}' "
            f"(attempt {attempts + 1}/{max_attempts}, commit {commit[:12]}, no ao-coder)"
        )
        guard_exc_kind = ""
        guard_exc_detail = ""
        try:
            pr = run_cmd(
                [str(GIT_GUARD), "--push-only", str(repo), target_branch],
                repo,
                timeout=guard_timeout,
            )
        except subprocess.TimeoutExpired:
            pr = None
            guard_exc_kind = "timeout"
            guard_exc_detail = f"git-guard push retry timed out after {guard_timeout}s"
        except OSError as exc:
            pr = None
            guard_exc_kind = "os_error"
            guard_exc_detail = f"git-guard push retry failed to launch: {exc}"

        if pr is None:
            clean_detail = format_git_guard_output(guard_exc_detail)
            log(f"[{name}] git-guard {guard_exc_kind} for push retry of {task_id}: {clean_detail}")
            return block_push_pending(
                guard_failure=guard_exc_kind,
                issues=[f"{clean_detail} (local commit {commit[:12]} kept on '{target_branch}')"],
                commit=commit,
                commit_msg=commit_msg,
                attempts=attempts,
                max_attempts=max_attempts,
                guard_output=clean_detail,
                raw_output="",
                round_no=0,
            )

        raw_out = f"{pr.stdout or ''}\n{pr.stderr or ''}"
        guard_out = format_git_guard_output(raw_out)
        parsed = parse_git_guard_result(raw_out)

        if pr.returncode == 0:
            log(f"[{name}] push retry succeeded for task {task_id} on branch '{target_branch}'; continuing PR/CI flow")
            outcome, _ = finish_after_push_success(
                commit_msg=commit_msg,
                round_no=0,
                allow_ci_rework=False,
            )
            return outcome

        if pr.returncode == GIT_GUARD_REBASE_CONFLICT_EXIT:
            detail = _truncate_detail(str(parsed.get("error") or guard_out or "rebase conflict"), 300)
            conflict_commit = str(parsed.get("commit") or head or commit).strip()
            issues = [
                f"Rebase conflict while retrying push for task {task_id} on branch '{target_branch}' "
                f"(local commit {conflict_commit[:12] or commit[:12]} kept): {detail}. "
                f"Resolve manually in {repo} (`git pull --rebase origin {target_branch}`, resolve conflicts, "
                "`git rebase --continue`, `git push`), then requeue/retry."
            ]
            return block_push_pending(
                guard_failure="rebase_conflict",
                issues=issues,
                commit=conflict_commit,
                commit_msg=commit_msg,
                attempts=attempts,
                max_attempts=max_attempts,
                guard_output=guard_out,
                raw_output=raw_out,
                round_no=0,
            )

        if pr.returncode == GIT_GUARD_PUSH_PENDING_EXIT:
            detail = _truncate_detail(str(parsed.get("error") or guard_out or "push failed"), 300)
            new_commit = str(parsed.get("commit") or git_head(repo) or commit).strip()
            new_head = git_head(repo)
            if new_commit and not git_commit_exists(repo, new_commit):
                new_commit = new_head if git_commit_exists(repo, new_head) else commit
            attempts += 1
            if attempts >= max_attempts:
                issues = [
                    f"Push retry failed {attempts}/{max_attempts} times for task {task_id} on branch "
                    f"'{target_branch}' (local commit {new_commit[:12] or commit[:12]} kept): {detail}. "
                    f"Inspect {repo}, push manually, or rerun the task."
                ]
                return block_push_pending(
                    guard_failure="push_retry_exhausted",
                    issues=issues,
                    commit=new_commit,
                    commit_msg=commit_msg,
                    attempts=attempts,
                    max_attempts=max_attempts,
                    guard_output=guard_out,
                    raw_output=raw_out,
                    round_no=0,
                )
            delay = push_retry_delay_sec(retry_cfg, attempts)
            next_retry_at = iso_after_seconds(delay)
            store_push_pending(
                commit=new_commit,
                commit_msg=commit_msg,
                error_detail=detail,
                attempts=attempts,
                max_attempts=max_attempts,
                next_retry_at=next_retry_at,
                guard_output=guard_out,
            )
            log(
                f"[{name}] PUSH PENDING retry failed for task {task_id} "
                f"({attempts}/{max_attempts}; commit {new_commit[:12]} kept locally): {detail}; "
                f"next retry after {delay:.0f}s"
            )
            record_history(
                "retry_later",
                error=("push_pending: " + detail)[:500],
                commit_msg=commit_msg,
                pushed=False,
            )
            restore_default_branch_if_switched()
            return "retry_later"

        # Any other non-zero exit (hard refusal / unexpected) blocks with guard details.
        failure_kind = classify_git_guard_failure(raw_out)
        issues = [
            f"Guard refused (rc={pr.returncode}) during push retry for task {task_id} on "
            f"branch '{target_branch}' (local commit {commit[:12]} kept): {guard_out or 'no output'}"
        ]
        return block_push_pending(
            guard_failure=failure_kind,
            issues=issues,
            commit=commit,
            commit_msg=commit_msg,
            attempts=attempts,
            max_attempts=max_attempts,
            guard_output=guard_out,
            raw_output=raw_out,
            round_no=0,
        )

    if push_pending_marker is not None:
        return retry_push_without_coder()

    # 2. Coder <-> Test Gate <-> Reviewer loop
    for rnd in range(1, max_rounds + 1):
        history_rounds = rnd
        cycle_ctx["history_rounds"] = rnd
        with _STATE_MEM_LOCK:
            active_task = pstate.get("active_task")
            if isinstance(active_task, dict):
                active_task["round"] = rnd
        save_state(state, project_name=name)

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

        task_tier = normalize_task_tier(plan.get("tier"))
        coder_prompt = (
            f"TASK ID: {task_id}\n"
            f"TITLE: {title}\n"
            f"TARGET BRANCH: {target_branch}\n"
            f"INSTRUCTIONS:\n{plan.get('instructions', '')}\n\n"
            f"ACCEPTANCE CRITERIA:\n"
            + "\n".join(f"- {c}" for c in acceptance_criteria)
            + f"\n\nFILES TO CHECK FIRST: {', '.join(files_to_check)}\n"
            + f"VERIFICATION COMMAND: {test_cmd or '(choose appropriate repo test/lint check)'}"
            + restored_section
            + rework_section
        )
        ok, _, coder_model = invoke_opencode(
            repo, "ao-coder", coder_prompt, cfg, state, f"coder-{task_id}-r{rnd}", proj=proj, tier=task_tier
        )
        remember_history_model(coder_model)
        if not ok:
            if not allow_dirty and git_is_dirty(repo):
                stash_worktree_changes(repo, task_id, prefix="interrupted")
            restore_default_branch_if_switched()
            with _STATE_MEM_LOCK:
                pstate["active_task"] = None
                pstate["last_status"] = f"coder_failed:{task_id}"
            if queue_task_id is not None:
                update_queue_item_status(qpath, queue_task_id, proj, "pending", {"last_error": "coder_failed"})
            save_state(state, project_name=name)
            record_history("retry_later", error="coder_failed")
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

        scope_violations = check_diff_scope_guardrails(repo, plan, proj, cfg)
        if scope_violations:
            for violation in scope_violations:
                if violation not in review_issues:
                    review_issues.append(violation)
                log(f"[{name}] {violation} (round {rnd}/{max_rounds})")
            log(f"[{name}] diff scope guardrail FAILED on round {rnd}/{max_rounds}")
            continue

        # Reviewer step
        with _STATE_MEM_LOCK:
            pstate["last_status"] = f"reviewing:{task_id}:r{rnd}"
        save_state(state, project_name=name)
        rev_prompt = (
            f"Review changes for task {task_id} on branch '{target_branch}': {title}\n"
            f"ACCEPTANCE CRITERIA:\n"
            + "\n".join(f"- {c}" for c in acceptance_criteria)
            + f"\n\nTEST GATE RESULT:\n{test_summary}\n\n"
            "Inspect `git status --short` and `git diff` and output ONLY the verdict JSON."
        )
        ok, rev_out, reviewer_model = invoke_opencode(
            repo, "ao-reviewer", rev_prompt, cfg, state, f"reviewer-{task_id}-r{rnd}", proj=proj, tier=task_tier
        )
        remember_history_model(reviewer_model)
        if not ok:
            if not allow_dirty and git_is_dirty(repo):
                stash_worktree_changes(repo, task_id, prefix="interrupted")
            restore_default_branch_if_switched()
            with _STATE_MEM_LOCK:
                pstate["active_task"] = None
                pstate["last_status"] = f"reviewer_failed:{task_id}"
            if queue_task_id is not None:
                update_queue_item_status(qpath, queue_task_id, proj, "pending", {"last_error": "reviewer_failed"})
            save_state(state, project_name=name)
            record_history("retry_later", error="reviewer_failed")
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
                with _STATE_MEM_LOCK:
                    pstate["completed"].append(
                        {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "pushed": False}
                    )
                    pstate["active_task"] = None
                    pstate["last_status"] = f"approved_no_push:{task_id}"
                    _clear_state_push_pending(pstate, task_id)
                if queue_task_id is not None:
                    update_queue_item_status(
                        qpath, queue_task_id, proj, "done",
                        {
                            "branch": target_branch,
                            "pushed": False,
                            "push_pending": None,
                            "last_error": None,
                        },
                    )
                save_state(state, project_name=name)
                record_history("done", commit_msg=commit_msg, pushed=False)
                return "done"

            guard_timeout = resolve_git_guard_timeout(plan, proj, cfg)
            guard_exc_kind = ""
            guard_exc_detail = ""
            try:
                pr = run_cmd(
                    [str(GIT_GUARD), str(repo), commit_msg, target_branch],
                    repo,
                    timeout=guard_timeout,
                )
            except subprocess.TimeoutExpired:
                pr = None
                guard_exc_kind = "timeout"
                guard_exc_detail = f"git-guard timed out after {guard_timeout}s"
            except OSError as exc:
                pr = None
                guard_exc_kind = "os_error"
                guard_exc_detail = f"git-guard failed to launch: {exc}"

            if pr is None:
                clean_detail = format_git_guard_output(guard_exc_detail)
                log(
                    f"[{name}] git-guard {guard_exc_kind} for task {task_id}: "
                    f"{clean_detail}"
                )
                return block_after_guard_failure(
                    commit_msg=commit_msg,
                    failure_kind=guard_exc_kind,
                    output=clean_detail,
                    issues=[clean_detail],
                    round_no=rnd,
                )

            if pr.returncode == GIT_GUARD_NO_CHANGES_EXIT:
                guard_out = format_git_guard_output(f"{pr.stdout or ''}\n{pr.stderr or ''}")
                log(
                    f"[{name}] git-guard reported NO STAGED CHANGES for task {task_id}: "
                    f"{guard_out or 'no_changes_to_commit'}"
                )
                if not allow_dirty and git_is_dirty(repo):
                    stash_blocked_changes(repo, task_id)
                no_changes_meta: dict[str, Any] = {
                    "branch": target_branch,
                    "pushed": False,
                    "last_error": "no_changes_to_commit",
                    "issues": ["no_changes_to_commit"],
                }
                with _STATE_MEM_LOCK:
                    pstate["blocked"].append(
                        {
                            "task_id": task_id,
                            "title": title,
                            "source": source,
                            "at": now_iso(),
                            **no_changes_meta,
                        }
                    )
                    pstate["active_task"] = None
                    pstate["last_status"] = f"blocked:{task_id}"
                    _clear_state_push_pending(pstate, task_id)
                if queue_task_id is not None:
                    update_queue_item_status(
                        qpath, queue_task_id, proj, "blocked", {**no_changes_meta, "push_pending": None}
                    )
                save_state(state, project_name=name)
                record_history("blocked", error="no_changes_to_commit", pushed=False)
                restore_default_branch_if_switched()
                return "blocked"
            if pr.returncode == GIT_GUARD_PUSH_PENDING_EXIT:
                raw_guard_out = f"{pr.stdout or ''}\n{pr.stderr or ''}"
                guard_out = format_git_guard_output(raw_guard_out)
                parsed = parse_git_guard_result(raw_guard_out)
                error_detail = _truncate_detail(
                    str(parsed.get("error") or guard_out or "push failed after commit"), 300
                )
                log(
                    f"[{name}] git-guard committed but push/rebase failed for task {task_id}: "
                    f"{guard_out or 'push failed'}"
                )
                return enter_push_pending(
                    commit_msg=commit_msg,
                    structured=parsed,
                    error_detail=error_detail,
                    guard_output=guard_out,
                    raw_output=raw_guard_out,
                    round_no=rnd,
                )
            if pr.returncode == GIT_GUARD_REBASE_CONFLICT_EXIT:
                raw_guard_out = f"{pr.stdout or ''}\n{pr.stderr or ''}"
                guard_out = format_git_guard_output(raw_guard_out)
                parsed = parse_git_guard_result(raw_guard_out)
                detail = _truncate_detail(
                    str(parsed.get("error") or guard_out or "rebase conflict"), 300
                )
                conflict_commit = str(parsed.get("commit") or git_head(repo) or "").strip()
                log(
                    f"[{name}] git-guard REBASE CONFLICT for task {task_id} on "
                    f"branch '{target_branch}' (commit kept locally): {guard_out or 'conflict'}"
                )
                issues = [
                    f"Rebase conflict against origin/{target_branch} for task {task_id} "
                    f"(local commit {conflict_commit[:12] or 'unknown'} kept): {detail}. "
                    f"Resolve manually in {repo} (`git pull --rebase origin {target_branch}`, "
                    "resolve conflicts, `git rebase --continue`, `git push`), then requeue/retry."
                ]
                return block_after_guard_failure(
                    commit_msg=commit_msg,
                    failure_kind="rebase_conflict",
                    output=guard_out,
                    issues=issues,
                    round_no=rnd,
                    extra_meta={"commit": conflict_commit, "branch": target_branch},
                )
            if pr.returncode != 0:
                raw_guard_out = f"{pr.stdout or ''}\n{pr.stderr or ''}"
                guard_out = format_git_guard_output(raw_guard_out)
                failure_kind = classify_git_guard_failure(raw_guard_out)
                log(
                    f"[{name}] git-guard FAILED ({failure_kind}, rc={pr.returncode}): "
                    f"{guard_out or 'no output'}"
                )
                if failure_kind == "hook_failure" and rnd < max_rounds:
                    hook_issue = (
                        f"Pre-commit/git-guard hook rejected commit "
                        f"'{commit_msg.splitlines()[0]}' (rc={pr.returncode}):\n"
                        f"{guard_out or 'no hook output'}"
                    )
                    if hook_issue not in review_issues:
                        review_issues.append(hook_issue)
                    log(
                        f"[{name}] retrying after git-guard hook failure on round "
                        f"{rnd}/{max_rounds}: {guard_out or 'no hook output'}"
                    )
                    continue
                prefix = (
                    f"Hook failed (rc={pr.returncode})"
                    if failure_kind == "hook_failure"
                    else f"Guard refused (rc={pr.returncode})"
                )
                return block_after_guard_failure(
                    commit_msg=commit_msg,
                    failure_kind=failure_kind,
                    output=guard_out,
                    issues=[f"{prefix}: {guard_out or 'no output'}"],
                    round_no=rnd,
                )

            outcome, ci_review_issues = finish_after_push_success(
                commit_msg=commit_msg,
                round_no=rnd,
                allow_ci_rework=True,
            )
            if outcome == "ci_retry":
                review_issues = ci_review_issues
                continue
            return outcome

        review_issues = _to_str_list(verdict.get("issues")) or ["Changes requested"]
        log(f"[{name}] CHANGES_REQUESTED on round {rnd}/{max_rounds}: {verdict.get('summary', '')}")

    # Exhausted review rounds — stash safely so nothing is lost and keep repo clean
    if not allow_dirty and git_is_dirty(repo):
        stash_blocked_changes(repo, task_id)
    restore_default_branch_if_switched()
    final_issues = review_issues[-3:]
    final_error = "; ".join(final_issues)[:300] or "review_rejected"
    with _STATE_MEM_LOCK:
        pstate["blocked"].append(
            {"task_id": task_id, "title": title, "source": source, "branch": target_branch, "at": now_iso(), "last_error": final_error, "issues": final_issues}
        )
        pstate["active_task"] = None
        pstate["last_status"] = f"blocked:{task_id}"
        _clear_state_push_pending(pstate, task_id)
    if queue_task_id is not None:
        update_queue_item_status(
            qpath, queue_task_id, proj, "blocked",
            {"branch": target_branch, "last_error": final_error, "issues": final_issues, "push_pending": None},
        )
    save_state(state, project_name=name)
    record_history("blocked", error="; ".join(review_issues[-3:])[:500])
    log(f"[{name}] BLOCKED task {task_id} after {max_rounds} rounds; moving on.")
    return "blocked"


class RunCoordinator:
    """Lock-protected shared state for concurrent per-repo worker threads."""

    def __init__(
        self,
        project_names: list[str],
        *,
        max_tasks_per_run: int = 0,
        max_concurrency: int = 1,
        stop_event: threading.Event | None = None,
    ) -> None:
        self.project_names = list(project_names)
        self.max_tasks_per_run = max(0, int(max_tasks_per_run or 0))
        self.max_concurrency = max(1, int(max_concurrency or 1))
        self.stop_event = stop_event if stop_event is not None else threading.Event()
        self._cond = threading.Condition(threading.Lock())
        self._concurrency = threading.BoundedSemaphore(self.max_concurrency)
        self._slots_used = 0
        self._tasks_processed = 0
        self._limit_reached = False
        self._dispatch_stopped = False
        self._statuses: dict[str, str] = {name: "starting" for name in self.project_names}
        self._worker_failures: list[str] = []

    @property
    def tasks_processed(self) -> int:
        with self._cond:
            return self._tasks_processed

    @property
    def limit_reached(self) -> bool:
        with self._cond:
            return self._limit_reached

    @property
    def worker_failures(self) -> list[str]:
        with self._cond:
            return list(self._worker_failures)

    def report_worker_failure(self, name: str, detail: str) -> None:
        with self._cond:
            self._worker_failures.append(f"{name}: {detail}")
            self._statuses[name] = "failed"
            self._dispatch_stopped = True
            self.stop_event.set()
            self._cond.notify_all()

    def should_stop(self) -> bool:
        return self.stop_event.is_set() or stop_requested() or self.limit_reached

    def stop(self) -> None:
        with self._cond:
            self._dispatch_stopped = True
            self.stop_event.set()
            self._cond.notify_all()

    def acquire_task_slot(self, timeout: float = 0.25) -> bool:
        """Reserve permission to run one project cycle.

        Reserving before dispatch guarantees max_tasks_per_run is never overshot
        by workers starting concurrently; idle/skip cycles release their slot.
        """
        while True:
            with self._cond:
                if self.stop_event.is_set() or stop_requested() or self._dispatch_stopped:
                    return False
                if self.max_tasks_per_run and self._tasks_processed >= self.max_tasks_per_run:
                    self._limit_reached = True
                    self._dispatch_stopped = True
                    self._cond.notify_all()
                    return False
                if not self.max_tasks_per_run or self._slots_used < self.max_tasks_per_run:
                    self._slots_used += 1
                    return True
                self._cond.wait(timeout=timeout)

    def finish_task_slot(self, processed: bool) -> None:
        with self._cond:
            if processed:
                self._tasks_processed += 1
                if self.max_tasks_per_run and self._tasks_processed >= self.max_tasks_per_run:
                    self._limit_reached = True
                    self._dispatch_stopped = True
            else:
                self._slots_used = max(0, self._slots_used - 1)
            self._cond.notify_all()

    def acquire_concurrency(self, timeout: float = 0.25) -> bool:
        while True:
            if self.stop_event.is_set() or stop_requested() or self.limit_reached:
                return False
            if self._concurrency.acquire(timeout=timeout):
                return True

    def release_concurrency(self) -> None:
        try:
            self._concurrency.release()
        except ValueError:
            pass

    def set_status(self, name: str, status: str) -> None:
        with self._cond:
            self._statuses[name] = status
            self._cond.notify_all()

    def mark_busy(self, name: str) -> None:
        self.set_status(name, "busy")

    def mark_idle(self, name: str) -> None:
        self.set_status(name, "idle")

    def maybe_notify_idle(self, state: dict[str, Any]) -> bool:
        """Fire the busy->idle desktop notification once all workers are idle."""
        should_notify = False
        with self._cond:
            if not self.project_names:
                return False
            if any(self._statuses.get(n, "starting") != "idle" for n in self.project_names):
                return False
            with _STATE_MEM_LOCK:
                if not state.get("idle_notified", False):
                    state["idle_notified"] = True
                    should_notify = True
        if not should_notify:
            return False
        notify_macos("Orchestrator", "All enabled repos have no pending tasks.")
        save_state(state)
        log("Transitioned busy -> idle; sent desktop notification.")
        return True


def _worker_wait_or_stop(delay_sec: float) -> bool:
    """Sleep up to delay_sec for worker restart backoff, returning True on stop."""
    deadline = time.monotonic() + max(0.0, float(delay_sec))
    while True:
        if stop_requested():
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        if _STOP_EVENT.wait(timeout=min(remaining, _STOP_POLL_SEC)):
            return True


def run_repo_worker(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    *,
    dry_run: bool = False,
    no_push: bool = False,
    allow_dirty: bool = False,
    force_orchestrator: bool = False,
    once: bool = False,
    max_tasks_per_run: int = 0,
    coordinator: RunCoordinator | None = None,
    guard_paths: list[pathlib.Path] | None = None,
    watch_queues: bool = True,
    idle_log_interval_sec: int | None = None,
) -> list[str]:
    """Run one repo worker loop and supervise fatal worker failures.

    Unexpected exceptions are logged and the worker is restarted with bounded
    exponential backoff (configurable via ``worker_restart_backoff_sec`` /
    ``worker_restart_max_backoff_sec``). After ``worker_max_restarts``
    consecutive failures the exception is re-raised so the runner can exit
    nonzero for the watchdog to restart. Graceful stop and KeyboardInterrupt
    are never retried.
    """
    name = proj["name"]
    if coordinator is None:
        coordinator = RunCoordinator(
            [name], max_tasks_per_run=max_tasks_per_run, max_concurrency=1
        )
    initial_backoff = max(
        0.01, _cfg_float(cfg, "worker_restart_backoff_sec", _WORKER_RESTART_INITIAL_BACKOFF_SEC)
    )
    max_backoff = max(
        initial_backoff,
        _cfg_float(cfg, "worker_restart_max_backoff_sec", _WORKER_RESTART_MAX_BACKOFF_SEC),
    )
    max_restarts = max(1, _cfg_int(cfg, "worker_max_restarts", _WORKER_MAX_RESTARTS))
    outcomes: list[str] = []
    restarts = 0
    delay = initial_backoff
    while True:
        try:
            outcomes.extend(
                _run_repo_worker_loop(
                    proj,
                    cfg,
                    state,
                    dry_run=dry_run,
                    no_push=no_push,
                    allow_dirty=allow_dirty,
                    force_orchestrator=force_orchestrator,
                    once=once,
                    max_tasks_per_run=max_tasks_per_run,
                    coordinator=coordinator,
                    guard_paths=guard_paths,
                    watch_queues=watch_queues,
                    idle_log_interval_sec=idle_log_interval_sec,
                )
            )
            return outcomes
        except Exception as exc:
            log(f"[{name}] WORKER ERROR ({type(exc).__name__}): {exc}")
            if stop_requested() or coordinator.should_stop():
                log(f"[{name}] Graceful stop requested; not restarting crashed worker.")
                return outcomes
            if once:
                coordinator.set_status(name, "failed")
                raise
            restarts += 1
            if restarts > max_restarts:
                coordinator.set_status(name, "failed")
                log(
                    f"[{name}] WORKER FATAL: {restarts - 1}/{max_restarts} restarts exhausted; "
                    "propagating error so the runner exits nonzero for watchdog restart."
                )
                raise
            coordinator.set_status(name, "restarting")
            log(
                f"[{name}] restarting worker in {delay:.2f}s "
                f"(restart {restarts}/{max_restarts} after {type(exc).__name__}: {exc})"
            )
            if _worker_wait_or_stop(delay):
                log(f"[{name}] Graceful stop requested during worker restart backoff; exiting cleanly.")
                return outcomes
            delay = min(delay * 2.0, max_backoff)


def _run_repo_worker_loop(
    proj: dict[str, Any],
    cfg: dict[str, Any],
    state: dict[str, Any],
    *,
    dry_run: bool = False,
    no_push: bool = False,
    allow_dirty: bool = False,
    force_orchestrator: bool = False,
    once: bool = False,
    max_tasks_per_run: int = 0,
    coordinator: RunCoordinator | None = None,
    guard_paths: list[pathlib.Path] | None = None,
    watch_queues: bool = True,
    idle_log_interval_sec: int | None = None,
) -> list[str]:
    """Strictly FIFO single-repo worker loop for parallel execution.

    Only this thread runs cycles for `proj`, so no two tasks ever run
    concurrently inside the same repo. Returns the cycle outcomes it produced.
    """
    name = proj["name"]
    if coordinator is None:
        coordinator = RunCoordinator(
            [name], max_tasks_per_run=max_tasks_per_run, max_concurrency=1
        )
    if guard_paths is None:
        guard_paths = [BASE_DIR] + [pathlib.Path(proj["path"])]
    per_proj_watch = queue_watch_paths([proj], cfg)
    pause_sec = max(0, _cfg_int(cfg, "pause_between_tasks_sec", 15))
    wait_sec = max(60, _cfg_int(cfg, "pause_when_idle_sec", 300))
    if idle_log_interval_sec is None:
        idle_log_interval = max(60, _cfg_int(cfg, "idle_log_interval_sec", 3600))
    else:
        idle_log_interval = max(60, idle_log_interval_sec)

    outcomes: list[str] = []
    last_guard_reason = ""
    last_idle_log_at = 0.0
    cycles = 0

    while True:
        if coordinator.should_stop():
            break
        if stop_requested():
            break
        if once and cycles >= 1:
            break

        if not dry_run:
            sync_shared_state_from_disk(state, project_name=name)
            now_m = time.monotonic()
            guard_ok, guard_reason = check_preflight_guards(cfg, state, guard_paths)
            if not guard_ok:
                if guard_reason_key(guard_reason) != guard_reason_key(last_guard_reason) or (
                    now_m - last_idle_log_at
                ) >= idle_log_interval:
                    log(f"Pre-flight guard active ({guard_reason}); pausing worker for {name}.")
                    last_guard_reason = guard_reason
                    last_idle_log_at = now_m
                coordinator.set_status(name, "guarded")
                if once:
                    break
                if wait_for_queue_or_stop(_GUARD_RECHECK_SEC, [], watch_queues=False):
                    break
                continue
            last_guard_reason = ""

        if not coordinator.acquire_task_slot():
            break
        processed = False
        outcome = "error"
        try:
            coordinator.mark_busy(name)
            if not coordinator.acquire_concurrency():
                break
            try:
                outcome = run_project_cycle(
                    proj,
                    cfg,
                    state,
                    dry_run=dry_run,
                    no_push=no_push,
                    allow_dirty=allow_dirty,
                    force_orchestrator=force_orchestrator,
                )
            except Exception as exc:
                log(f"[{name}] UNHANDLED ERROR: {type(exc).__name__}: {exc}")
            finally:
                coordinator.release_concurrency()
            processed = outcome in {"done", "blocked"}
        except Exception as exc:
            log(f"[{name}] UNHANDLED WORKER ERROR: {type(exc).__name__}: {exc}")
        finally:
            coordinator.finish_task_slot(processed=processed)
        outcomes.append(outcome)
        cycles += 1
        # Match sequential behavior: force_orchestrator applies to the first pass only.
        force_orchestrator = False

        if processed:
            last_idle_log_at = 0.0
            with _STATE_MEM_LOCK:
                was_notified = bool(state.get("idle_notified"))
                if was_notified:
                    state["idle_notified"] = False
            if was_notified:
                save_state(state)

        if outcome in {"idle", "skip"}:
            coordinator.mark_idle(name)
            if not once:
                coordinator.maybe_notify_idle(state)
        else:
            coordinator.set_status(name, "paused")

        if once:
            break
        if coordinator.limit_reached or coordinator.should_stop():
            break
        if stop_requested():
            log(f"[{name}] Graceful stop requested; worker exiting cleanly.")
            break

        if outcome in {"idle", "skip"}:
            now_m = time.monotonic()
            if (now_m - last_idle_log_at) >= idle_log_interval:
                log(f"[{name}] No progress in pass; waiting up to {wait_sec}s (watch_queues={watch_queues})...")
                last_idle_log_at = now_m
            if wait_for_queue_or_stop(wait_sec, per_proj_watch, watch_queues=watch_queues):
                log(f"[{name}] Graceful stop requested during idle sleep; worker exiting cleanly.")
                break
        else:
            if pause_sec > 0 and wait_for_queue_or_stop(pause_sec, [], watch_queues=False):
                log(f"[{name}] Graceful stop requested during task pause; worker exiting cleanly.")
                break

    return outcomes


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
    parser.add_argument(
        "--max-tasks",
        type=int,
        default=None,
        help="Maximum number of completed/blocked tasks to process in this run (0 = unlimited)",
    )
    parser.add_argument(
        "--max-parallel-repos",
        type=int,
        default=None,
        help="Max enabled repos processed concurrently (0 = all enabled projects; default config max_parallel_repos=1)",
    )
    parser.add_argument(
        "--prune-logs",
        action="store_true",
        help="Delete expired per-step logs and patch files from logs/ and exit",
    )
    parser.add_argument(
        "--stats",
        action="store_true",
        help="Print task run history summary from state/history.jsonl and exit",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="With --stats or --reconcile, print the result as JSON",
    )
    parser.add_argument(
        "--requeue",
        metavar="TASK_ID",
        help="Reset a blocked/in_progress task to pending for --project NAME and exit (no proxy/LLM needed)",
    )
    parser.add_argument(
        "--reconcile",
        action="store_true",
        help="Report queue-versus-state drift for enabled projects and exit (dry-run; no proxy/LLM needed)",
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        help="With --reconcile, repair reported drift (requires the runner to be stopped)",
    )
    args = parser.parse_args()

    if args.json and not (args.stats or args.reconcile):
        parser.error("--json requires --stats or --reconcile")
    if args.apply and not args.reconcile:
        parser.error("--apply requires --reconcile")
    if args.stats:
        summary = summarize_history()
        if args.json:
            print(json.dumps(summary, indent=2, sort_keys=True))
        else:
            print(format_history_summary(summary))
        return 0

    cfg = load_json(pathlib.Path(args.config), {})
    retention_days = max(0, _cfg_int(cfg, "log_retention_days", 14))
    if args.prune_logs:
        rotated = rotate_core_logs(LOGS_DIR)
        if rotated:
            log(f"Rotated {rotated} oversized core log(s) in {LOGS_DIR}.")
        if retention_days <= 0:
            log(f"Log pruning disabled (log_retention_days={retention_days}); nothing to prune.")
            return 0
        removed = prune_old_logs(LOGS_DIR, retention_days)
        log(f"Pruned {removed} expired log/patch file(s) older than {retention_days} day(s) from {LOGS_DIR}.")
        return 0

    if args.requeue:
        if not args.project:
            log("ERROR: --requeue requires --project NAME")
            return 2
        matches = [p for p in cfg.get("projects", []) if p.get("name") == args.project]
        if not matches:
            log(f"ERROR: project '{args.project}' not found in {args.config}")
            return 2
        return requeue_task(matches[0], cfg, args.requeue)

    if args.reconcile:
        all_projects = cfg.get("projects", [])
        if args.project:
            projects = [p for p in all_projects if p.get("name") == args.project]
            if not projects:
                print(f"ERROR: project '{args.project}' not found in {args.config}", file=sys.stderr)
                return 2
        else:
            projects = [p for p in all_projects if p.get("enabled", False)]
        lock_fh = None
        try:
            if args.apply:
                lock_path = STATE_PATH.with_name("runner.lock")
                lock_path.parent.mkdir(parents=True, exist_ok=True)
                lock_fh = lock_path.open("a+", encoding="utf-8")
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    print(
                        "ERROR: --reconcile --apply requires the runner to be stopped "
                        "(state/runner.lock is held).",
                        file=sys.stderr,
                    )
                    return 1
            result = reconcile_projects(projects, cfg, apply=args.apply)
        finally:
            if lock_fh is not None:
                try:
                    fcntl.flock(lock_fh.fileno(), fcntl.LOCK_UN)
                finally:
                    lock_fh.close()
        if args.json:
            print(json.dumps(result, indent=2, sort_keys=True))
        else:
            print(format_reconcile_report(result))
        if result.get("errors"):
            return 1
        if not args.apply and result.get("had_drift"):
            return 1
        return 0

    state = load_json(STATE_PATH, {"projects": {}, "daily_usage": {}, "idle_notified": False})
    state.setdefault("idle_notified", False)
    seed_state_progress_baseline(state)
    proxy_url = cfg.get("proxy_url", DEFAULT_PROXY_URL)
    watch_queues = bool(cfg.get("watch_queues", True))
    max_tasks_per_run = (
        max(0, args.max_tasks)
        if args.max_tasks is not None
        else max(0, _cfg_int(cfg, "max_tasks_per_run", 0))
    )
    idle_log_interval_sec = max(60, _cfg_int(cfg, "idle_log_interval_sec", 3600))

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
    effective_parallel = resolve_max_parallel_repos(cfg, args.max_parallel_repos, len(projects))
    mode = "parallel" if effective_parallel > 1 else "sequential"
    project_names = ", ".join(str(proj.get("name", "?")) for proj in projects)
    log(
        f"Startup: mode={mode} max_parallel_repos={effective_parallel} "
        f"enabled_projects=[{project_names}]"
    )
    watch_paths = queue_watch_paths(projects, cfg)
    guard_paths = [BASE_DIR] + [pathlib.Path(proj["path"]) for proj in projects]

    last_prune_at = 0.0
    if not args.dry_run:
        recover_interrupted_state(projects, cfg, state, allow_dirty=args.allow_dirty)
        rotated = rotate_core_logs(LOGS_DIR)
        removed = prune_old_logs(LOGS_DIR, retention_days)
        last_prune_at = time.monotonic()
        if rotated:
            log(f"Startup log rotation: rotated {rotated} oversized core log(s).")
        if removed:
            log(f"Startup log cleanup: pruned {removed} expired file(s) (> {retention_days}d).")

    if not args.dry_run and effective_parallel > 1:
        while True:
            if stop_requested():
                log("Graceful stop requested; exiting cleanly before starting workers.")
                return 0
            sync_shared_state_from_disk(state)
            guard_ok, guard_reason = check_preflight_guards(cfg, state, guard_paths)
            if guard_ok:
                break
            log(f"Pre-flight guard active ({guard_reason}); pausing pass.")
            if args.once:
                log("Pre-flight guard active with --once; exiting without running tasks.")
                return 1
            if wait_for_queue_or_stop(_GUARD_RECHECK_SEC, [], watch_queues=False):
                log("Graceful stop requested during guard sleep; exiting cleanly.")
                return 0

        coordinator = RunCoordinator(
            [proj["name"] for proj in projects],
            max_tasks_per_run=max_tasks_per_run,
            max_concurrency=effective_parallel,
        )
        worker_kwargs = dict(
            dry_run=False,
            no_push=args.no_push,
            allow_dirty=args.allow_dirty,
            force_orchestrator=args.force_orchestrator,
            max_tasks_per_run=max_tasks_per_run,
            coordinator=coordinator,
            guard_paths=guard_paths,
            watch_queues=watch_queues,
            idle_log_interval_sec=idle_log_interval_sec,
        )
        if args.once:
            once_failures: list[str] = []
            once_failures_lock = threading.Lock()

            def _run_once(proj: dict[str, Any]) -> list[str]:
                try:
                    return run_repo_worker(proj, cfg, state, once=True, **worker_kwargs)
                except Exception as exc:
                    log(f"[{proj['name']}] WORKER ERROR: {type(exc).__name__}: {exc}")
                    with once_failures_lock:
                        once_failures.append(f"{proj['name']}: {type(exc).__name__}: {exc}")
                    return []

            with ThreadPoolExecutor(max_workers=effective_parallel) as pool:
                futures = [pool.submit(_run_once, proj) for proj in projects]
                for fut in futures:
                    try:
                        fut.result()
                    except Exception as exc:
                        log(f"Parallel --once worker error: {type(exc).__name__}: {exc}")
                        with once_failures_lock:
                            once_failures.append(f"{type(exc).__name__}: {exc}")
            if coordinator.limit_reached:
                log(f"Reached max_tasks_per_run ({max_tasks_per_run}); exiting cleanly.")
                return EXIT_MAX_TASKS
            if once_failures:
                log(
                    "Parallel --once worker failure(s); exiting nonzero for watchdog restart: "
                    + "; ".join(once_failures)
                )
                return 1
            return 0

        worker_threads: list[threading.Thread] = []
        for proj in projects:
            def _run_worker(p: dict[str, Any] = proj) -> None:
                try:
                    run_repo_worker(p, cfg, state, once=False, **worker_kwargs)
                except BaseException as exc:
                    detail = f"{type(exc).__name__}: {exc}"
                    log(f"[{p['name']}] WORKER ERROR: {detail}")
                    coordinator.report_worker_failure(str(p["name"]), detail)
                    # Wake any idle workers so main can exit nonzero promptly.
                    _STOP_EVENT.set()

            th = threading.Thread(target=_run_worker, name=f"repo-worker-{proj['name']}")
            worker_threads.append(th)
        for th in worker_threads:
            th.start()
        for th in worker_threads:
            th.join()
        if coordinator.limit_reached:
            log(f"Reached max_tasks_per_run ({max_tasks_per_run}); exiting cleanly.")
            return EXIT_MAX_TASKS
        failures = coordinator.worker_failures
        if failures:
            log(
                "Worker failure(s) detected; exiting nonzero for watchdog restart: "
                + "; ".join(failures)
            )
            return 1
        return 0

    tasks_processed = 0
    last_idle_log_at = 0.0
    last_guard_reason = ""

    while True:
        if not args.once and not args.dry_run and stop_requested():
            log("Graceful stop requested; exiting cleanly before next pass.")
            break

        if not args.dry_run:
            now_m = time.monotonic()
            if (now_m - last_prune_at) >= 86400:
                rotated = rotate_core_logs(LOGS_DIR)
                removed = prune_old_logs(LOGS_DIR, retention_days)
                last_prune_at = now_m
                if rotated:
                    log(f"Daily log rotation: rotated {rotated} oversized core log(s).")
                if removed:
                    log(f"Daily log cleanup: pruned {removed} expired file(s) (> {retention_days}d).")

            sync_shared_state_from_disk(state)
            guard_ok, guard_reason = check_preflight_guards(cfg, state, guard_paths)
            if not guard_ok:
                if guard_reason_key(guard_reason) != guard_reason_key(last_guard_reason) or (
                    now_m - last_idle_log_at
                ) >= idle_log_interval_sec:
                    log(f"Pre-flight guard active ({guard_reason}); pausing pass.")
                    last_guard_reason = guard_reason
                    last_idle_log_at = now_m
                if args.once:
                    log("Pre-flight guard active with --once; exiting without running tasks.")
                    return 1
                if wait_for_queue_or_stop(_GUARD_RECHECK_SEC, [], watch_queues=False):
                    log("Graceful stop requested during guard sleep; exiting cleanly.")
                    return 0
                continue
            last_guard_reason = ""

        any_progress = False
        outcomes: list[str] = []
        guard_paused_reason = ""
        for idx, proj in enumerate(projects):
            if not args.once and not args.dry_run and stop_requested():
                log("Graceful stop requested; exiting cleanly before next project.")
                break
            if idx > 0 and not args.dry_run:
                sync_shared_state_from_disk(state)
                mid_ok, mid_reason = check_preflight_guards(cfg, state, guard_paths)
                if not mid_ok:
                    guard_paused_reason = mid_reason
                    break
            outcome = "error"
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
                if outcome in {"done", "blocked"}:
                    any_progress = True
                    tasks_processed += 1
                    last_idle_log_at = 0.0
                    with _STATE_MEM_LOCK:
                        was_notified = bool(state.get("idle_notified"))
                        if was_notified:
                            state["idle_notified"] = False
                    if was_notified:
                        save_state(state)
            except Exception as exc:
                outcomes.append("error")
                log(f"[{proj['name']}] UNHANDLED ERROR: {type(exc).__name__}: {exc}")

            if max_tasks_per_run and tasks_processed >= max_tasks_per_run:
                log(f"Reached max_tasks_per_run ({max_tasks_per_run}); exiting cleanly.")
                return EXIT_MAX_TASKS

            if not args.once and not args.dry_run:
                if stop_requested():
                    log("Graceful stop requested; finished current task cleanly, exiting.")
                    break
                if outcome not in {"idle", "skip"}:
                    pause_sec = max(1, _cfg_int(cfg, "pause_between_tasks_sec", 15))
                    if wait_for_queue_or_stop(pause_sec, [], watch_queues=False):
                        log("Graceful stop requested during task pause; exiting cleanly.")
                        break

        if guard_paused_reason:
            now_m = time.monotonic()
            if guard_reason_key(guard_paused_reason) != guard_reason_key(last_guard_reason) or (
                now_m - last_idle_log_at
            ) >= idle_log_interval_sec:
                log(f"Pre-flight guard active ({guard_paused_reason}); pausing pass.")
                last_guard_reason = guard_paused_reason
                last_idle_log_at = now_m
            if args.once:
                log("Pre-flight guard active with --once; exiting without running tasks.")
                return 1
            if wait_for_queue_or_stop(_GUARD_RECHECK_SEC, [], watch_queues=False):
                log("Graceful stop requested during guard sleep; exiting cleanly.")
                return 0
            continue

        if args.once or args.dry_run or stop_requested():
            break

        # Clear force flag after the first pass so future idle passes stay quiet
        args.force_orchestrator = False

        if not any_progress:
            # Fire macOS notification once on busy -> idle transition when no tasks remain
            all_idle_or_skipped = pass_is_all_idle(outcomes)
            should_notify = False
            if all_idle_or_skipped:
                with _STATE_MEM_LOCK:
                    if not state.get("idle_notified", False):
                        state["idle_notified"] = True
                        should_notify = True
            if should_notify:
                notify_macos("Orchestrator", "All enabled repos have no pending tasks.")
                save_state(state)
                log("Transitioned busy -> idle; sent desktop notification.")

            now_m = time.monotonic()
            wait_sec = select_pass_wait_sec(outcomes, cfg)
            if (now_m - last_idle_log_at) >= idle_log_interval_sec:
                if all_idle_or_skipped:
                    log(f"No progress in pass; waiting up to {wait_sec}s (watch_queues={watch_queues})...")
                else:
                    summary = ", ".join(sorted(set(outcomes)))
                    log(
                        f"Retryable pass outcomes ({summary}); retrying after up to {wait_sec}s "
                        f"(watch_queues={watch_queues})..."
                    )
                last_idle_log_at = now_m
            if wait_for_queue_or_stop(wait_sec, watch_paths, watch_queues=watch_queues):
                if all_idle_or_skipped:
                    log("Graceful stop requested during idle sleep; exiting cleanly.")
                else:
                    log("Graceful stop requested during retry backoff; exiting cleanly.")
                return 0

    return 0


if __name__ == "__main__":
    sys.exit(main())
