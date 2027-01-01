#!/usr/bin/env bash
set -euo pipefail

DIR="$(cd "$(dirname "$0")" && pwd)"

usage() {
  cat <<'EOF'
Usage: ./cleanup.sh [options]

Manual maintenance script for Agent Orchestrator. Dry-run by default: nothing
is deleted, archived, or modified unless --apply is passed.

Sections:
  1. Orchestrator logs: in --apply mode runs `python3 runner.py --prune-logs`;
     in dry-run lists expired per-step *.log/*.patch files in logs/ older than
     --days while preserving runner.log*, proxy.log*, watchdog.log*.
  2. Queue archiving: moves status=="done" items with updated_at older than
     --days from queues/<project>.json into queues/archive/<project>.json
     atomically (deduplicated by task_id). Never touches pending, in_progress,
     or blocked items, and never removes task IDs from state/state.json.
  3. OpenCode data: inspects ~/.local/share/opencode/{log,shell,snapshot,worktree}
     (or --opencode-dir) for entries older than --days. Skips cleanup and warns
     if any opencode process is running. Never touches opencode.db.
  4. Repo hygiene report (ALWAYS report-only): lists leftover ao-interrupted-*/
     ao-blocked-* git stash entries and non-default local branches for enabled
     repos in projects.json. Never drops stashes or deletes branches.

Options:
  --apply              Delete/archive expired files (default: dry-run)
  --dry-run            Report only, change nothing (default)
  --days N             Age threshold in days (default: 14)
  --skip-logs          Skip section 1 (orchestrator logs)
  --skip-archive       Skip section 2 (done queue archiving)
  --skip-opencode      Skip section 3 (OpenCode data)
  --skip-audit         Skip section 4 (stash/branch audit)
  --opencode-dir PATH  Override OpenCode data dir (for testing)
  --queues-dir PATH    Override queues dir (for testing)
  --help, -h           Show this help and exit
EOF
}

APPLY=0
DAYS=14
SKIP_LOGS=0
SKIP_ARCHIVE=0
SKIP_OPENCODE=0
SKIP_AUDIT=0
OPENCODE_DIR="${HOME}/.local/share/opencode"
QUEUES_DIR="${DIR}/queues"

while [[ $# -gt 0 ]]; do
  case "$1" in
    --apply)
      APPLY=1
      shift
      ;;
    --dry-run)
      APPLY=0
      shift
      ;;
    --days)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --days requires a value" >&2
        exit 2
      fi
      DAYS="$2"
      shift 2
      ;;
    --days=*)
      DAYS="${1#*=}"
      shift
      ;;
    --skip-logs)
      SKIP_LOGS=1
      shift
      ;;
    --skip-archive)
      SKIP_ARCHIVE=1
      shift
      ;;
    --skip-opencode)
      SKIP_OPENCODE=1
      shift
      ;;
    --skip-audit)
      SKIP_AUDIT=1
      shift
      ;;
    --opencode-dir)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --opencode-dir requires a path" >&2
        exit 2
      fi
      OPENCODE_DIR="$2"
      shift 2
      ;;
    --opencode-dir=*)
      OPENCODE_DIR="${1#*=}"
      shift
      ;;
    --queues-dir)
      if [[ $# -lt 2 ]]; then
        echo "ERROR: --queues-dir requires a path" >&2
        exit 2
      fi
      QUEUES_DIR="$2"
      shift 2
      ;;
    --queues-dir=*)
      QUEUES_DIR="${1#*=}"
      shift
      ;;
    --help|-h)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: unknown argument: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

if ! [[ "$DAYS" =~ ^[0-9]+$ ]]; then
  echo "ERROR: --days must be a non-negative integer (got: ${DAYS})" >&2
  exit 2
fi

CLEANUP_ROOT="$DIR" \
CLEANUP_APPLY="$APPLY" \
CLEANUP_DAYS="$DAYS" \
CLEANUP_SKIP_LOGS="$SKIP_LOGS" \
CLEANUP_SKIP_ARCHIVE="$SKIP_ARCHIVE" \
CLEANUP_SKIP_OPENCODE="$SKIP_OPENCODE" \
CLEANUP_SKIP_AUDIT="$SKIP_AUDIT" \
CLEANUP_OPENCODE_DIR="$OPENCODE_DIR" \
CLEANUP_QUEUES_DIR="$QUEUES_DIR" \
python3 - <<'PY'
from __future__ import annotations

import contextlib
import datetime as dt
import fcntl
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time


def _env_flag(name: str) -> bool:
    return os.environ.get(name, "0") == "1"


ROOT = pathlib.Path(os.environ["CLEANUP_ROOT"]).resolve()
APPLY = _env_flag("CLEANUP_APPLY")
DAYS = int(os.environ["CLEANUP_DAYS"])
SKIP_LOGS = _env_flag("CLEANUP_SKIP_LOGS")
SKIP_ARCHIVE = _env_flag("CLEANUP_SKIP_ARCHIVE")
SKIP_OPENCODE = _env_flag("CLEANUP_SKIP_OPENCODE")
SKIP_AUDIT = _env_flag("CLEANUP_SKIP_AUDIT")
OPENCODE_DIR = pathlib.Path(os.environ["CLEANUP_OPENCODE_DIR"]).expanduser()
QUEUES_DIR = pathlib.Path(os.environ["CLEANUP_QUEUES_DIR"]).expanduser()
LOGS_DIR = ROOT / "logs"
PROJECTS_FILE = ROOT / "projects.json"

CORE_LOG_PREFIXES = ("runner.log", "proxy.log", "watchdog.log")
PROTECTED_BRANCHES = {"main", "master", "staging", "production", "prod"}
OPENCODE_SUBDIRS = ("log", "shell", "snapshot", "worktree")


def header(title: str) -> None:
    print(f"\n=== {title} ===")


def fmt_mtime(ts: float) -> str:
    return dt.datetime.fromtimestamp(ts).astimezone().strftime("%Y-%m-%d %H:%M")


def human_size(n: int) -> str:
    size = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024 or unit == "TB":
            return f"{int(size)} B" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{n} B"


def atomic_write_json(path: pathlib.Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    try:
        mode = path.stat().st_mode & 0o777
    except OSError:
        mode = 0o644
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp"
    )
    tmp = pathlib.Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Section 1: Orchestrator logs
# ---------------------------------------------------------------------------
def section_logs() -> None:
    header("1. Orchestrator logs")
    if SKIP_LOGS:
        print("Skipped (--skip-logs).")
        return
    if APPLY:
        runner_py = ROOT / "runner.py"
        if not runner_py.is_file():
            print(f"WARNING: {runner_py} not found; cannot prune logs.")
            return
        print("Running: python3 runner.py --prune-logs")
        result = subprocess.run(
            ["python3", "runner.py", "--prune-logs"], cwd=str(ROOT), check=False
        )
        if result.returncode != 0:
            print(f"WARNING: runner.py --prune-logs exited with status {result.returncode}.")
        return

    if not LOGS_DIR.is_dir():
        print(f"Logs directory not found: {LOGS_DIR}")
        return
    cutoff = time.time() - (DAYS * 86400)
    expired: list[tuple[pathlib.Path, float]] = []
    for entry in sorted(LOGS_DIR.iterdir()):
        if not entry.is_file():
            continue
        if entry.name.startswith(CORE_LOG_PREFIXES):
            continue
        if entry.suffix not in {".log", ".patch"}:
            continue
        try:
            mtime = entry.stat().st_mtime
        except OSError:
            continue
        if mtime < cutoff:
            expired.append((entry, mtime))
    if not expired:
        print(f"No expired per-step logs/patches older than {DAYS} day(s) in {LOGS_DIR}.")
    else:
        print(
            f"Would delete {len(expired)} expired per-step log/patch file(s) "
            f"older than {DAYS} day(s):"
        )
        for path, mtime in expired:
            print(f"  - {path.name} (modified {fmt_mtime(mtime)})")
    print("Preserved core logs: runner.log*, proxy.log*, watchdog.log*.")


# ---------------------------------------------------------------------------
# Section 2: Queue archiving
# ---------------------------------------------------------------------------
def parse_updated_at(value: object) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed


def load_queue_file(path: pathlib.Path) -> tuple[list[object], dict | None] | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"  WARNING: could not read {path.name}: {exc}")
        return None
    if isinstance(data, list):
        return data, None
    if isinstance(data, dict) and isinstance(data.get("tasks"), list):
        return list(data["tasks"]), data
    print(f"  WARNING: skipping {path.name}: expected a JSON list or {{\"tasks\": [...]}}")
    return None


def load_archive_entries(path: pathlib.Path) -> list[dict] | None:
    if not path.exists():
        return []
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"  WARNING: could not read existing archive {path.name}: {exc}")
        return None
    if isinstance(data, dict) and isinstance(data.get("tasks"), list):
        data = data["tasks"]
    if not isinstance(data, list):
        print(
            f"  WARNING: existing archive {path.name} has an unexpected shape; "
            "refusing to overwrite it."
        )
        return None
    if any(not isinstance(item, dict) for item in data):
        print(
            f"  WARNING: existing archive {path.name} contains non-object entries; "
            "refusing to overwrite it."
        )
        return None
    return list(data)


@contextlib.contextmanager
def queue_file_lock(path: pathlib.Path):
    """Serialize queue mutations on runner.py's matching <queue>.lock file."""
    lock_path = path.with_name(path.name + ".lock")
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def split_archivable(
    items: list[object], cutoff: dt.datetime
) -> tuple[list[dict], list[object]]:
    to_archive: list[dict] = []
    remaining: list[object] = []
    for item in items:
        if isinstance(item, dict) and item.get("status") == "done":
            updated = parse_updated_at(item.get("updated_at"))
            if updated is not None and updated < cutoff:
                to_archive.append(item)
                continue
        remaining.append(item)
    return to_archive, remaining


def section_archive() -> None:
    header("2. Queue archiving (done items only)")
    if SKIP_ARCHIVE:
        print("Skipped (--skip-archive).")
        return
    if not QUEUES_DIR.is_dir():
        print(f"Queues directory not found: {QUEUES_DIR}")
        return
    now = dt.datetime.now(dt.timezone.utc)
    cutoff = now - dt.timedelta(days=DAYS)
    archive_dir = QUEUES_DIR / "archive"
    moved_any = False

    for qpath in sorted(QUEUES_DIR.glob("*.json")):
        if qpath.name == "_template.json" or not qpath.is_file():
            continue
        if not APPLY:
            loaded = load_queue_file(qpath)
            if loaded is None:
                continue
            items, _wrapper = loaded
            to_archive, _remaining = split_archivable(items, cutoff)
            if not to_archive:
                continue
            stem = qpath.stem
            ids = [str(item.get("task_id", "")) for item in to_archive]
            moved_any = True
            print(
                f"Would archive {len(to_archive)} done item(s) from {qpath.name} "
                f"to archive/{stem}.json: {', '.join(ids)}"
            )
            continue

        # APPLY: hold the same <queue>.lock flock used by runner.py/discover.py
        # and re-read the queue inside the lock so concurrent runner updates
        # (status changes, appends, reordering) are preserved.
        with queue_file_lock(qpath):
            loaded = load_queue_file(qpath)
            if loaded is None:
                continue
            items, wrapper = loaded
            to_archive, remaining = split_archivable(items, cutoff)
            if not to_archive:
                continue
            stem = qpath.stem
            archive_path = archive_dir / f"{stem}.json"
            existing = load_archive_entries(archive_path)
            if existing is None:
                print(
                    f"  Skipping {qpath.name}: existing archive archive/{stem}.json is "
                    "unreadable or unexpected; leaving queue and archive untouched."
                )
                continue
            seen: set[str] = set()
            merged: list[dict] = []
            for entry in existing:
                tid = str(entry.get("task_id", ""))
                if tid and tid in seen:
                    continue
                if tid:
                    seen.add(tid)
                merged.append(entry)
            added = 0
            for entry in to_archive:
                tid = str(entry.get("task_id", ""))
                if tid and tid in seen:
                    continue
                if tid:
                    seen.add(tid)
                merged.append(entry)
                added += 1

            atomic_write_json(archive_path, merged)
            if wrapper is not None:
                updated_wrapper = dict(wrapper)
                updated_wrapper["tasks"] = remaining
                atomic_write_json(qpath, updated_wrapper)
            else:
                atomic_write_json(qpath, remaining)
            moved_any = True
            print(
                f"Archived {added} done item(s) from {qpath.name} to "
                f"archive/{stem}.json (skipped {len(to_archive) - added} duplicate task_id); "
                f"{len(remaining)} item(s) left in queue."
            )

    if not moved_any:
        print(f"No done queue items older than {DAYS} day(s) to archive.")
    print("state/state.json is never modified by this section.")


# ---------------------------------------------------------------------------
# Section 3: OpenCode data
# ---------------------------------------------------------------------------
def _ancestor_pids() -> set[int]:
    pids: set[int] = set()
    pid = os.getpid()
    for _ in range(32):
        if pid <= 0 or pid in pids:
            break
        pids.add(pid)
        try:
            result = subprocess.run(
                ["ps", "-o", "ppid=", "-p", str(pid)],
                capture_output=True,
                text=True,
                check=False,
                timeout=5,
            )
        except (OSError, subprocess.SubprocessError):
            break
        raw = result.stdout.strip().split()
        if not raw:
            break
        try:
            ppid = int(raw[0])
        except ValueError:
            break
        if ppid <= 1:
            break
        pid = ppid
    return pids


def _running_opencode_pids() -> list[str] | None:
    try:
        result = subprocess.run(
            ["pgrep", "-f", "opencode"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        print(f"  WARNING: could not run pgrep: {exc}")
        return None
    if result.returncode not in (0, 1):
        err = (result.stderr or "").strip()
        print(
            f"  WARNING: pgrep failed with status {result.returncode}"
            + (f" ({err})" if err else "")
        )
        return None
    ancestors = _ancestor_pids()
    pids: list[str] = []
    for line in result.stdout.splitlines():
        token = line.strip()
        if not token:
            continue
        if not token.isdigit():
            print(f"  WARNING: pgrep returned unexpected output: {token!r}")
            return None
        if int(token) in ancestors:
            continue
        pids.append(token)
    return pids


def opencode_db_reminder(oc_dir: pathlib.Path) -> None:
    db_path = oc_dir / "opencode.db"
    if db_path.is_file():
        try:
            size = human_size(db_path.stat().st_size)
        except OSError:
            size = "unknown size"
        print(
            f"Reminder: {db_path} ({size}) is NEVER deleted or modified by cleanup.sh. "
            "To reclaim space, stop the opencode service first, then vacuum it manually "
            "(e.g. `sqlite3 <path> 'VACUUM;'`)."
        )
    else:
        print(
            f"Reminder: opencode.db was not found at {db_path}; cleanup.sh never "
            "deletes or modifies opencode.db."
        )


def remove_entry(path: pathlib.Path) -> bool:
    try:
        if path.is_symlink() or path.is_file():
            path.unlink()
            return True
        if path.is_dir():
            shutil.rmtree(path)
            return True
    except OSError as exc:
        print(f"  WARNING: failed to remove {path}: {exc}")
    return False


def section_opencode() -> None:
    header("3. OpenCode data")
    if SKIP_OPENCODE:
        print("Skipped (--skip-opencode).")
        return
    if not OPENCODE_DIR.is_dir():
        print(f"OpenCode data directory not found: {OPENCODE_DIR}")
        return

    running = _running_opencode_pids()
    if running is None:
        print(
            "WARNING: could not determine whether opencode is running; refusing "
            "destructive OpenCode cleanup to avoid deleting files in active use."
        )
        opencode_db_reminder(OPENCODE_DIR)
        return
    if running:
        print(
            "WARNING: opencode process(es) are running (PIDs: "
            f"{', '.join(running)}). Skipping destructive OpenCode cleanup to avoid "
            "deleting files in active use."
        )
        print("Stop opencode first (e.g. `opencode service stop` or `./stop.sh --all`) and re-run.")
        opencode_db_reminder(OPENCODE_DIR)
        return

    cutoff = time.time() - (DAYS * 86400)
    total_found = 0
    total_removed = 0
    for subdir_name in OPENCODE_SUBDIRS:
        subdir = OPENCODE_DIR / subdir_name
        if not subdir.is_dir():
            continue
        old_entries: list[tuple[pathlib.Path, float]] = []
        for entry in sorted(subdir.iterdir()):
            if entry.name == "opencode.db":
                continue
            try:
                mtime = entry.stat(follow_symlinks=False).st_mtime
            except OSError:
                continue
            if mtime < cutoff:
                old_entries.append((entry, mtime))
        if not old_entries:
            continue
        total_found += len(old_entries)
        if APPLY:
            removed = 0
            for entry, mtime in old_entries:
                if remove_entry(entry):
                    removed += 1
            total_removed += removed
            print(
                f"Removed {removed}/{len(old_entries)} entry(ies) older than {DAYS} "
                f"day(s) from {subdir_name}/."
            )
        else:
            print(f"Would remove {len(old_entries)} entry(ies) older than {DAYS} day(s) from {subdir_name}/:")
            for entry, mtime in old_entries:
                print(f"  - {entry.name} (modified {fmt_mtime(mtime)})")

    if total_found == 0:
        print(f"No entries older than {DAYS} day(s) in {OPENCODE_DIR}/{{log,shell,snapshot,worktree}}.")
    elif APPLY:
        print(f"OpenCode cleanup complete: removed {total_removed} entry(ies).")
    opencode_db_reminder(OPENCODE_DIR)


# ---------------------------------------------------------------------------
# Section 4: Repo hygiene audit (report-only)
# ---------------------------------------------------------------------------
def section_audit() -> None:
    header("4. Repo hygiene report (report-only)")
    if SKIP_AUDIT:
        print("Skipped (--skip-audit).")
        return
    print("Report-only: no git stashes are dropped and no branches are deleted.")
    if not PROJECTS_FILE.is_file():
        print(f"No projects.json found at {PROJECTS_FILE}; nothing to audit.")
        return
    try:
        cfg = json.loads(PROJECTS_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        print(f"WARNING: could not read {PROJECTS_FILE}: {exc}")
        return
    projects = cfg.get("projects", []) if isinstance(cfg, dict) else []
    if not isinstance(projects, list):
        projects = []

    enabled = [
        proj
        for proj in projects
        if isinstance(proj, dict) and bool(proj.get("enabled", False))
    ]
    if not enabled:
        print("No enabled repos in projects.json.")
        return

    for proj in enabled:
        name = str(proj.get("name") or proj.get("path") or "unknown")
        raw_path = str(proj.get("path") or "").strip()
        repo = pathlib.Path(raw_path).expanduser() if raw_path else pathlib.Path()
        print(f"\n[{name}] {repo}")
        if not raw_path or not (repo / ".git").exists():
            print("  (not a git repository; skipping)")
            continue
        configured_branch = str(proj.get("branch") or "").strip()
        skip_branches = set(PROTECTED_BRANCHES)
        if configured_branch:
            skip_branches.add(configured_branch)

        try:
            stash_res = subprocess.run(
                ["git", "-C", str(repo), "stash", "list", "--format=%gd%x09%gs"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"  (failed to read git stash list: {exc})")
            stash_res = None
        if stash_res is not None and stash_res.returncode == 0:
            leftovers: list[str] = []
            for line in stash_res.stdout.splitlines():
                if not line.strip():
                    continue
                parts = line.split("\t", 1)
                ref = parts[0].strip()
                subject = parts[1].strip() if len(parts) > 1 else ""
                if "ao-interrupted-" in subject or "ao-blocked-" in subject:
                    leftovers.append(f"{ref} {subject}")
            if leftovers:
                print("  Leftover ao-* stashes:")
                for item in leftovers:
                    print(f"    - {item}")
            else:
                print("  Leftover ao-* stashes: none")

        try:
            branch_res = subprocess.run(
                ["git", "-C", str(repo), "for-each-ref", "--format=%(refname:short)", "refs/heads/"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            print(f"  (failed to read git branches: {exc})")
            continue
        if branch_res.returncode != 0:
            err = (branch_res.stderr or "").strip()
            print(f"  (failed to list branches: {err})")
            continue
        branches = [
            b.strip()
            for b in branch_res.stdout.splitlines()
            if b.strip() and b.strip() not in skip_branches
        ]
        if branches:
            print("  Non-default local branches:")
            for branch in branches:
                print(f"    - {branch}")
        else:
            print("  Non-default local branches: none")


def main() -> int:
    mode = "APPLY" if APPLY else "DRY-RUN"
    print(
        f"cleanup.sh [{mode}] root={ROOT} days={DAYS} "
        f"queues={QUEUES_DIR} opencode={OPENCODE_DIR}"
    )
    section_logs()
    section_archive()
    section_opencode()
    section_audit()
    if APPLY:
        print("\nApply complete. state/state.json was not modified; audit section was report-only.")
    else:
        print("\nDry-run complete: nothing was deleted or modified. Re-run with --apply to make changes.")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
PY
