# Usage & Setup Guide

## Prerequisites

- **OS:** macOS or Linux (Windows is unsupported).
- **Python 3.10+** with a virtual environment containing `fastapi`, `uvicorn`, `httpx`, and `python-dotenv` (installed in `.venv/`).
- **OpenCode CLI** installed (auto-detected from `PATH`, falling back to `~/.opencode/bin/opencode`, or override via `OPENCODE_BIN`).
- **OpenCode background service** (default): with `opencode_standalone: false` (the code default), `opencode run` reuses the shared background server. Start it once with `opencode service start` (check with `opencode service status`). If you prefer self-contained runs, set `opencode_standalone: true`.
- **OpenCode agent definitions:** copy the bundled templates from `agents/` into `~/.config/opencode/agents/`:
  - `ao-orchestrator.md` (read-only task selector returning strict JSON)
  - `ao-coder.md` (focused single-task implementer; never commits/pushes)
  - `ao-reviewer.md` (read-only diff reviewer returning `APPROVED` / `CHANGES_REQUESTED` JSON)
- **OpenCode provider config** pointing `tokenrouter-local/*` at `http://127.0.0.1:47821/v1` (and optionally extra providers at `http://127.0.0.1:47821/providers/openrouter/v1` or `http://127.0.0.1:47821/providers/groq/v1`).
- **Target git repositories** with an `origin` remote and a clean `staging` branch (or whatever `branch` you configure in `projects.json`).
- **Optional Linux desktop notifications:** `notify-send` (`libnotify`). On headless Linux servers, notifications are skipped silently.

## First-Time Setup

```bash
# 1. Create virtualenv and install proxy dependencies
python3 -m venv .venv
.venv/bin/pip install fastapi uvicorn httpx python-dotenv

# 2. Install bundled OpenCode agent templates
mkdir -p ~/.config/opencode/agents
cp agents/ao-*.md ~/.config/opencode/agents/

# 2b. Start the shared OpenCode background service (or set opencode_standalone: true)
opencode service start

# 3. Configure API key(s) and retry settings
cp .env.example .env
# Edit .env and set TOKENROUTER_API_KEY=... (and optionally OPENROUTER_API_KEY / GROQ_API_KEY)

# 4. Configure target repositories
cp projects.example.json projects.json
# Edit projects.json: update paths, branch, test_cmd, and enabled flags

# 5. Create a queue file for an enabled project
cp queues/_template.json queues/my-project.json
# Edit queues/my-project.json with your pending tasks (optional per-task "branch"/"base_branch"/"depends_on")

# 6. Sanity-check without calling any LLM
./preview.sh
./runner.sh --dry-run
```

> `OPENCODE_BIN` is auto-detected from `PATH`, falling back to `~/.opencode/bin/opencode`. Set `OPENCODE_BIN` explicitly if `opencode` is installed elsewhere.

## CLI Reference

Every bash entrypoint supports `-h`/`--help` listing its flags and what they do
(`./start.sh --help`, `./stop.sh --help`, `./status.sh --help`, `./preview.sh --help`,
`./plan.sh --help`, `./runner.sh --help`, `./logs.sh --help`, `./cleanup.sh --help`).
The Python-backed wrappers (`preview.sh`, `runner.sh`, `plan.sh`) append the
underlying script's own `--help` output after their wrapper-specific notes.

### `preview.sh` — Inspect queues (0 LLM calls by default)

Thin bash wrapper around `preview.py` (uses `.venv/bin/python` when present); all arguments pass through.

```bash
./preview.sh                       # Enabled projects
./preview.sh --all                 # Include disabled projects
./preview.sh --project echo-gate   # One project
./preview.sh --discover            # Read-only ao-orchestrator preview on empty queues (requires proxy)
./preview.sh --hygiene             # Read-only audit of leftover ao stashes & extra local branches
./preview.sh --hygiene --all --json
```

`--hygiene` is strictly read-only (0 LLM calls) and never modifies git state. Per repo it lists
stashes matching `ao-interrupted-*` / `ao-blocked-*` and local branches other than
`main`/`master`/`staging`/`production`/`prod` and the project's configured branch. Missing or
non-git repo paths are reported gracefully as empty. `./status.sh` includes this report under
`=== REPO HYGIENE ===`.

### `plan.sh` — Plan tasks from the roadmap and populate queues

This is the native planning entrypoint: `ao-orchestrator` reads the project's
`ROADMAP.md`/`roadmap.md`, `MILESTONES.md`/`milestones/` (when present), `AGENTS.md`,
README, and recent commits, dedupes against the queue + completed/blocked history, and
appends suggested tasks to `queues/<project>.json` as `pending`, tagged
`"tier": "architecture"` (architectural/refactoring/core-logic — restricted to
`architecture_tier_models`, pauses on 429 instead of falling back to smaller
models; see `docs/CONFIGURATION.md`) or `"small"` (boilerplate/tests/formatting/
simple fixes — may spill over to smaller fallback models). `plan.sh` adds
`--enqueue` by default (it wraps `discover.py`, which remains the underlying script).
Never edits target repositories, never commits, and never pushes. Requires the proxy
running (`./start.sh`). If the `./start.sh` loop is running it will pick up enqueued
tasks automatically — run `./stop.sh` first if you want to review/edit queue entries
before execution.

```bash
./plan.sh --project echo-gate              # Plan 1 task from the roadmap and enqueue it as pending
./plan.sh --project echo-gate --count 3    # Plan up to 3 distinct tasks and enqueue them
./plan.sh --project echo-gate --dry-run    # Preview suggestions only; do not enqueue
./plan.sh --project nexestate --json       # Machine-readable JSON on stdout (logs go to stderr)
./plan.sh --all                            # Plan for all projects including disabled ones
```

### `runner.sh` — Task execution loop

Thin bash wrapper around `runner.py` (uses `.venv/bin/python` when present); all arguments pass through. For the long-running background loop, prefer `./start.sh`.

```bash
./runner.sh --dry-run                                 # Validate repos/branches/queues without LLM calls
./runner.sh --project echo-gate --once --no-push      # Single-pass test without committing/pushing
./runner.sh --project echo-gate --once                # Execute one task and push to staging if approved
./runner.sh --allow-dirty                             # Allow dirty worktrees (not recommended)
./runner.sh --max-tasks 5                             # Stop cleanly after 5 tasks (done/blocked); exits status 10
./runner.sh --prune-logs                              # Delete expired step logs/patches and exit
./runner.sh --stats                                   # Summarize state/history.jsonl and exit (no proxy/lock needed)
./runner.sh --stats --json                            # Same summary as machine-readable JSON
./runner.sh --project echo-gate --requeue my-task      # Reset blocked/in_progress task to pending (no proxy/LLM)
./runner.sh --reconcile                               # Dry-run queue/state drift report (no proxy/LLM)
./runner.sh --reconcile --apply                       # Repair reported drift (stop the runner first)
./runner.sh --reconcile --json                        # Machine-readable drift report
./runner.sh --force-orchestrator --once --no-push     # Bypass idle_none cache (only when queue_only=false)
```

**Pre-flight guards:** before each pass (and between projects), `runner.py` pauses for: low free disk (`min_free_disk_pct`, default `15`), battery (`pause_on_battery`, default `false`; pauses only while on battery below `pause_on_battery_pct`, default `20`, so a high-charge laptop keeps working; `pause_on_battery: false` disables it), or the daily call budget (`max_calls_per_day`, default `0` unlimited).

Battery charge is read from macOS `pmset -g batt` and Linux sysfs `power_supply` (`capacity`, or `energy_now`/`energy_full` and `charge_now`/`charge_full`). AC power or a charging battery never pauses. If the battery state or charge percent is unavailable (or with `pause_on_battery_pct: 0` for legacy behavior), the guard falls back safely: an unknown power source (`None`) never pauses, while a confirmed on-battery state with no readable percent pauses as before. Guard pauses re-check every 60s, log the reason (`low_disk:...`, `on_battery:15%<20%`, `daily_call_cap:...`), and honor `--once` by exiting `1` without running tasks.

### `logs.sh` — Live logs in one place

Tails `logs/runner.log`, `logs/proxy.log`, and `logs/watchdog.log` together (with
`==> logs/<name>.log <==` headers between chunks) so you no longer need three
separate `tail -f` terminals. Ctrl-C stops.

```bash
./logs.sh                          # Last 50 lines of all three logs, then follow live
./logs.sh runner                   # Only runner.log
./logs.sh proxy --lines 100        # Only proxy.log, last 100 lines, then follow
./logs.sh watchdog --no-follow     # Snapshot only; exits immediately
./logs.sh --lines 20 --no-follow   # Last 20 lines of all three; exits
```

`state/history.jsonl` is append-only per-task analytics: each `done`, `blocked`, or `retry_later` outcome adds one JSON line (`timestamp`, `project`, `task_id`, `source`, `branch`, `outcome`, `rounds`, `duration_sec`, `models_used`, `error`, `commit_msg`, `pushed`). The file is gitignored and survives proxy/runner restarts; `--stats` computes overall and per-project outcome counts, average rounds/duration, and first-pass approval rate (done tasks with `rounds == 1` / total done), skipping blank or corrupt lines.

Queue items may include `"depends_on": ["other-task-id"]`. `runner.py` only pops a pending task once every listed dependency is `done` (in `state.json` `completed` or as a `"status": "done"` queue item); unmet, blocked, missing, or self-referential dependencies are skipped with a waiting log line, and `preview.py` prints `(waiting on: ...)` next to gated tasks. Queues that omit `depends_on` are unaffected.

`--requeue TASK_ID` (always with `--project NAME`) resets a `blocked` or `in_progress` queue item back to `pending`, preserves its prior error as `previous_error`, removes the task ID from the project's state `blocked` list, and exits 0 without starting the proxy or calling any LLM. It exits non-zero if the project or task ID is not found. Runner saves merge the current project's `completed`/`blocked` progress against disk under `state/state.lock`, so an external requeue performed while a cycle is active is not overwritten by the runner's next save.

`--reconcile` is a no-proxy, no-LLM queue-versus-state audit for enabled projects (or `--project NAME`). It is a **dry-run by default and never modifies queue or state files**. It reports:

- `pending-in-queue-but-state-blocked`: queue item is `pending` while its `task_id` is still in state `blocked` (e.g., a stale `chain-mcp` entry after an interrupted requeue).
- `blocked-in-queue-missing-from-state`: queue item is `blocked` but absent from state `blocked`.
- `orphaned-in-progress`: queue item is stuck in `in_progress`.
- `completed-mismatch`: queue `done` missing from state `completed`, or state `completed` with a queue item not marked `done`.

Exit status is `0` when clean (or after a successful `--apply`) and `1` when dry-run drift is found (or on unreadable queues). Add `--reconcile --apply` to repair drift; `--apply` requires the runner to be stopped (`state/runner.lock` must be free) and uses the state/queue locks. Deterministic repair rules:

- queue `pending` + state `blocked`: the queue's pending state wins; the task is removed from state `blocked`.
- queue `blocked` missing from state: a state `blocked` entry is appended from the queue metadata (`last_error`, `issues`, branch/commit fields, with `issues`/`last_error` always populated).
- orphaned `in_progress`: marked `done` if in state `completed`, `blocked` if in state `blocked`, otherwise reset to `pending` with `last_error: "interrupted_before_completion"` and `recovered_at`.
- completed mismatches: queue `done` adds a matching state `completed` entry; state `completed` entries whose queue item is not `done` mark that queue item `done`.

`preview.py` (and `./status.sh`'s reconcile section) show these queue-versus-state conflicts explicitly under `conflicts:` instead of silently filtering conflicting queue entries out of view.

### `status.sh` — Concise status, conflict warnings, and JSON report

`./status.sh` defaults to a concise `--brief` view (no arguments needed) and also accepts `--json` for a machine-readable report. Existing useful sections are retained: proxy health summary, process state (PID files validated against command lines, plus `pgrep` discovery), repo hygiene, queue/state reconcile, and recent runner log.

```bash
./status.sh                 # Concise default/brief view
./status.sh --brief         # Explicit brief view
./status.sh --json          # JSON report (same sections plus raw proxy /health)
```

The brief/default output shows:

- **Proxy health summary** instead of dumping full `/health` JSON: `total_requests`, `total_success`, `total_429`, `total_retries`, retry sleep seconds, in-flight/queued counts, per-provider cooldowns, active key cooldown seconds, and per-model cooldowns.
- **Process state** for watchdog/proxy/runner and **active guard/worker status** (pre-flight guard reason when paused, plus per-project busy/idle/disabled worker state).
- **Per-project queue counts** (`pending`/`in_progress`/`blocked`/`done`, plus total) and **queue/state conflicts** from the same reconcile logic as `runner.py --reconcile`. Pending tasks remain counted even when state still marks them `blocked`, and the conflict is listed under `conflicts:`.
- **Enabled-project warnings**: notes that still say `Disabled` while `enabled=true`, dirty worktrees, wrong branches, or missing repo paths.
- Daily usage, repo hygiene, reconcile summary (with the `./runner.sh --reconcile --apply` fix command when drifting), and the last 15 lines of `logs/runner.log`.

`--json` emits one JSON object with `proxy` (summary + raw health), `processes`, `guard`, `workers`, `projects` (queue counts, state, worktree, conflicts, warnings), `reconcile`, `warnings`, `hygiene`, `daily_usage`, and `recent_runner_log`.

### Maintenance & Disk Cleanup

`runner.py` rotates all core logs automatically at 5 MB × 3 backups: `logs/runner.log` via rename under `logs/runner.log.lock`, and `logs/proxy.log`/`logs/watchdog.log` via copy-truncate in place under their own `.log.lock` files so uvicorn/watchdog append handles remain valid. It also prunes expired per-step logs and `.patch` files at startup and once every 24h while the loop is active (controlled by `log_retention_days`, default `14`; `0` disables pruning). When `--max-tasks`/`max_tasks_per_run` is reached, `runner.py` exits with status `10` and `start.sh`'s watchdog stops cleanly instead of restarting.

#### `cleanup.sh` — Manual maintenance (dry-run by default)

`cleanup.sh` is a manual maintenance script at the repo root. It changes **nothing** unless `--apply` is passed:

```bash
./cleanup.sh                                  # dry-run everything (default, --days 14)
./cleanup.sh --apply                          # prune logs, archive old done queue items, clean OpenCode data
./cleanup.sh --days 30                        # change the age threshold
./cleanup.sh --apply --skip-opencode --skip-audit
./cleanup.sh --help
```

Sections:

1. **Orchestrator logs:** dry-run lists expired per-step `*.log`/`*.patch` files in `logs/` older than `--days` while preserving `runner.log*`, `proxy.log*`, and `watchdog.log*`. With `--apply` it runs `python3 runner.py --prune-logs` (which uses `log_retention_days` from config).
2. **Queue archiving:** moves `status == "done"` items whose `updated_at` is older than `--days` from `queues/<project>.json` into `queues/archive/<project>.json` atomically (unique temp file + `os.replace`, deduplicated by `task_id`). `pending`, `in_progress`, and `blocked` items are never moved, `_template.json` is skipped, and `state/state.json` is never modified.
3. **OpenCode data:** inspects `~/.local/share/opencode/{log,shell,snapshot,worktree}` (or `--opencode-dir PATH`) for entries older than `--days`. If any `opencode` process is running (`pgrep -f opencode`), destructive cleanup is skipped with a clear warning. `opencode.db` is **never** deleted or modified; the script prints its size and reminds you to stop the OpenCode service before manually vacuuming it.
4. **Repo hygiene report (always report-only):** for enabled repos in `projects.json`, lists leftover `ao-interrupted-*`/`ao-blocked-*` git stash entries and non-default local branches (skipping `main`, `master`, `staging`, `production`, `prod`, and the repo's configured branch). It never drops stashes or deletes branches.

Flags: `--apply`, `--dry-run` (default), `--days N` (default `14`), `--skip-logs`, `--skip-archive`, `--skip-opencode`, `--skip-audit`, `--opencode-dir PATH`, `--queues-dir PATH`, `--help`.

For manual OpenCode cleanup of its own local cache/worktrees when no opencode run is active:

```bash
du -sh ~/.local/share/opencode/*
# Inspect before removing old worktrees/snapshots when no opencode run is active:
# find ~/.local/share/opencode/worktree -mindepth 1 -maxdepth 1 -mtime +14 -exec rm -rf {} +
# find ~/.local/share/opencode/snapshot -mindepth 1 -maxdepth 1 -mtime +14 -exec rm -rf {} +
# : > ~/.local/share/opencode/log/opencode.log
```

### Lifecycle scripts

```bash
./start.sh                                 # Start proxy (if stopped) + watchdog loop running runner.py
./start.sh --project echo-gate             # Same, passing extra args through to runner.py
./start.sh --max-tasks 5                   # One bounded batch; watchdog exits when runner exits 10
./start.sh --once --no-push                # One-shot foreground pass; no watchdog is started/looped
./start.sh --stats                         # One-shot stats print (also --dry-run/--prune-logs/--requeue/--reconcile)
./status.sh                                # Concise default status: proxy summary, PIDs, guard/workers, queue counts/conflicts, config warnings, hygiene, recent log
./status.sh --brief                        # Same concise view (default)
./status.sh --json                         # Machine-readable JSON report (same sections + raw proxy /health)
./stop.sh                                  # Graceful stop: wait for active task to finish, keep proxy running
./stop.sh --no-wait                        # Request graceful stop and return immediately
./stop.sh --force                          # Kill watchdog + runner + child opencode tree (next start auto-recovers)
./stop.sh --all                            # Graceful stop, then also stop proxy.py
```

**Lifecycle semantics:**

- **One-shot flags:** `--once`, `--dry-run`, `--stats`, `--prune-logs`, `--requeue`, and `--reconcile` run `runner.py` exactly once in the foreground and exit with its exit code; `start.sh` never starts or loops a watchdog for them. If a watchdog is already running, `start.sh` refuses the one-shot invocation (stop it first with `./stop.sh`). `--once` with an active pre-flight guard exits `1` consistently (before or between projects). One-shot flags that do not need the proxy (`--dry-run`, `--stats`, `--prune-logs`, `--requeue`, `--reconcile`) also skip proxy startup.
- **Watchdog restarts:** `runner.py` exit `10` (`--max-tasks`), exit `0` (clean completion), or `state/stop.requested` stop the watchdog cleanly. Other nonzero exits retry with exponential backoff (default `30s`, doubling, capped at `300s`) and stop after `5` consecutive failures (`AO_WATCHDOG_MAX_RETRIES`); a run lasting at least `AO_WATCHDOG_HEALTHY_RUN_SEC` (default `300s`) resets the failure streak. Override with `AO_WATCHDOG_RETRY_BASE_SEC`, `AO_WATCHDOG_RETRY_MAX_SEC`, `AO_WATCHDOG_MAX_RETRIES`, `AO_WATCHDOG_HEALTHY_RUN_SEC`.
- **PID validation & orphans:** `start.sh`/`stop.sh`/`status.sh` validate PID files against the process command line (so stale/reused PIDs are ignored and stale files removed) and discover watchdog/runner/proxy processes via `pgrep` even when PID files are missing. `stop.sh` stops orphan watchdogs even when no runner PID is present; the watchdog removes `watchdog.pid` on natural exit.

### `git_push_staging.sh` — Manual guard invocation

Usually called automatically by `runner.py`, but runnable directly:

```bash
./git_push_staging.sh /path/to/repo "feat(scope): message" staging
```

Exit codes: `0` committed and pushed, `1` refused/failed before or without an auto-retryable commit (wrong branch, missing origin, blocked or secret files, secret scan hit, gitleaks finding), `2` usage error, `3` no staged changes to commit, `4` commit created locally but `git pull --rebase` (non-conflict) or `git push` failed, and `5` commit created locally but `git pull --rebase` hit a conflict. Exit code `3` prints `[git-guard] No staged changes to commit (no_changes_to_commit).` and leaves the repo clean on the expected branch. `runner.py` treats `3` as a non-success outcome: it does not append `completed`, does not set `pushed=True`, and does not mark the queue item `done`; instead the task is recorded as `blocked` with `last_error: "no_changes_to_commit"` (and `pushed: false`) in state, the queue item, and run history.

When the guard exits non-zero, `runner.py` classifies the failure. **Hard guard refusals** (secret/sensitive-file refusal, wrong branch, missing remote, unresolved rebase conflict) block immediately with `last_error: "git_push_failed"` and `guard_failure: "hard_refusal"` in state/queue metadata. **Retryable hook failures** (pre-commit hooks such as `ruff-format`, `prettier`, `eslint`, commit-msg/commitlint, or build failures) are logged and appended to `review_issues` as ANSI-stripped, truncated output, then the next `ao-coder` round runs while `max_review_rounds` remain; on the final round they block with `guard_failure: "hook_failure"` plus `issues`, `guard_output`, `commit_msg`, and `round` metadata. The guard subprocess timeout is configurable via `git_guard_timeout_sec` (default `600`s, task > project > global); a timeout (`guard_failure: "timeout"`) or launch `OSError` (`guard_failure: "os_error"`) blocks cleanly with details and clears `active_task` instead of leaving the task stuck.

**Commit-then-push/rebase failures without coder rerun:** exit `4` and `5` print a machine-readable line `[git-guard] RESULT: {"status":"push_pending|rebase_conflict","branch":...,"commit":...,"error":...}` with the post-commit (or post-abort) `HEAD`. For exit `4`, if the worktree is clean and the recorded local commit exists at `HEAD` on the task branch, `runner.py` preserves the task as `pending` with `push_pending` metadata (`task_id`, `branch`, `commit`, `last_error`, `commit_msg`, `attempts`, `max_attempts`, `next_retry_at`, plus plan fields) on the queue item (and mirrored under `state.projects.<name>.push_pending` for non-queue/orchestrator tasks). It does not mark the task `blocked` or `completed`. On the next cycle, once the backoff window passes, `runner.py` invokes `git_push_staging.sh --push-only <repo> <branch>` to retry only pull/rebase and push for that existing local commit, without invoking `ao-coder`. Retries are bounded by `push_retry_max_attempts` (default `3`, including the initial failure) with exponential backoff from `push_retry_backoff_sec` (default `30`s, capped by `push_retry_max_backoff_sec`, default `900`s), resolved task > project > global. On success the marker is cleared and the normal PR/CI completion flow runs (with no coder rework on push retry). Exit `5` conflict (or a conflict on retry) aborts the rebase and blocks immediately with `guard_failure: "rebase_conflict"` plus actionable details (`commit`, `branch`, `issues`, `guard_output`); repeated failures block with `guard_failure: "push_retry_exhausted"` and attempt/commit metadata; a dirty worktree, missing commit, or moved `HEAD` blocks with `guard_failure: "push_retry_invalid"`. Hook feedback, `no_changes_to_commit`, and secret/safety refusals are unchanged.

`--push-only <repo_dir> [expected_branch]` can also be run manually to retry the pull/rebase and push for an existing local commit (it still refuses wrong branches/missing origin and never force-pushes):

```bash
./git_push_staging.sh --push-only /path/to/repo staging
```

## Recommended Solo-Dev Workflow

1. **Queue only what you intend to review** in `queues/<project>.json` (keep `queue_only: true`).
2. **Run `./start.sh`** to work through queued tasks sequentially on `staging`.
3. **Wait for the idle notification** (or run `./stop.sh`) before reviewing your `staging -> master` PR so commits don't shift under you mid-review.
4. **After merging**, optionally run `python3 discover.py --project <name> --count 3` to check for missed follow-ups, trim anything noisy, and re-run with `--enqueue` (or paste items into `queues/<project>.json`).

## Troubleshooting

- **`ERROR: TokenRouter queue proxy is not reachable`:** Run `./start.sh`, or check `logs/proxy.log`. Common cause: missing `TOKENROUTER_API_KEY` in `.env` or wrong `PROXY_PORT`.
- **`SKIP: working tree is dirty`:** Commit or stash manual edits in the target repo before running `runner.py`.
- **`SKIP: on branch 'X', expected 'staging'`:** Switch the repo to `staging` (or update `"branch"` in `projects.json`).
- **`git-guard REFUSING COMMIT`:** Check `logs/runner.log` for flagged filenames (`.env`, `.pem`, `.claude/`, `.repowise/`, etc.; `.env.example`/`.env.sample`/`.env.template` are exempt) or secret regex matches, or resolve rebase conflicts manually in the target repo.
- **Task blocked with `last_error: "no_changes_to_commit"`:** `git_push_staging.sh` exited `3` because the reviewer approved but no changes were staged (the coder produced no diff). The task is not marked `done` and `pushed` stays `false`; the repo remains clean on the expected branch. Requeue it with `python3 runner.py --project <name> --requeue <task_id>` after adjusting the task or coder output.
- **Task marked `blocked` after 3 rounds:** Inspect the saved diff in `logs/<repo>-blocked-<task_id>.patch` and `git stash list` in the target repo. Check `logs/<repo>-reviewer-<task_id>-r*.log` for the rejection reasons. After fixing or deciding to retry, run `python3 runner.py --project <name> --requeue <task_id>`.
- **Running slowly, or tasks stay `pending`/`retry_later` on rate limits:** Rate limits are enforced per account key with per-provider adaptive spacing (`TOKENROUTER_MIN_INTERVAL_SEC`/`OPENROUTER_MIN_INTERVAL_SEC`/`GROQ_MIN_INTERVAL_SEC`, `ADAPTIVE_*`). Check `./status.sh` (per-provider `current_interval_sec` and key/model cooldowns) and `logs/proxy.log` (`RETRY`/`COOLDOWN`/`KEY-FAILOVER`). Lower a provider's `*_MIN_INTERVAL_SEC` (or `ADAPTIVE_MAX_INTERVAL_SEC`) only if upstream tolerates faster calls; add pool keys (`<PREFIX>_API_KEY_2`/`<PREFIX>_API_KEYS`) to use more account buckets. `PROVIDER_COOLDOWN_SEC` is the fail-fast OpenRouter/Groq per-model cooldown fallback (code default `300.0`, `.env.example` tunes `15.0`); fail-fast requests rotate through healthy pool keys before returning `429`/`proxy_provider_cooldown`. A finite `MAX_ATTEMPTS` returns `503`/`proxy_max_attempts` after sustained 429s so the runner's fallback chain engages.
- **Task blocked with `guard_failure: "hook_failure"` / `"timeout"` / `"os_error"`:** Pre-commit hook failures (format/lint/build/commitlint) are retryable and feed their truncated, ANSI-stripped output into the next `ao-coder` round; check `logs/runner.log` for the guard output, or the blocked item's `guard_output`/`issues` metadata after the final round. Raise `git_guard_timeout_sec` (default `600`s, task > project > global) if hooks legitimately need longer; a timeout or launch `OSError` blocks cleanly with metadata instead of leaving `active_task` stuck. Hard refusals (secrets, wrong branch, missing remote) still block immediately.
- **Task blocked with `guard_failure: "push_retry_exhausted"` / `"rebase_conflict"` / `"push_retry_invalid"`:** Commit-then-push failures stay `pending` with `push_pending` metadata and are retried via `git_push_staging.sh --push-only` (no `ao-coder` rerun) with bounded exponential backoff (`push_retry_max_attempts` default `3`, `push_retry_backoff_sec` default `30`s, capped by `push_retry_max_backoff_sec` default `900`s). Rebase conflicts block immediately for manual resolution; exhausted retries or a dirty worktree/missing commit/moved `HEAD` block with `guard_failure` details. Resolve the repo state manually, then requeue with `python3 runner.py --project <name> --requeue <task_id>`.
- **Guard paused (`low_disk:...`, `on_battery:...`, `daily_call_cap:...`):** `./status.sh` shows the active guard reason; guard pauses re-check every 60s and `--once` exits `1` without running tasks. Free disk (`min_free_disk_pct`, default `15`), battery (`pause_on_battery` default `false`, pauses only while on battery below `pause_on_battery_pct` default `20`), or the daily call cap (`max_calls_per_day`, default `0` unlimited) caused the pause.
- **Watchdog gave up restarting `runner.py`:** Check `logs/watchdog.log`. Non-clean runner exits retry with exponential backoff (base `AO_WATCHDOG_RETRY_BASE_SEC` default `30s`, cap `AO_WATCHDOG_RETRY_MAX_SEC` default `300s`) and stop after `AO_WATCHDOG_MAX_RETRIES` (default `5`) consecutive failures; a run lasting at least `AO_WATCHDOG_HEALTHY_RUN_SEC` (default `300s`) resets the failure streak. Fix the underlying runner error, then `./start.sh`.
- **Model rotation seems stuck on one model or times out:** Per-role timeouts (`coder_timeout_sec` default `900`, `reviewer_timeout_sec`/`orchestrator_timeout_sec` default `300`; explicit role key overrides explicit `opencode_timeout_sec`, else role default) kill the whole subprocess group, and repeated rate-limit/fail-fast output aborts the invocation early (`early_abort_rate_limit_hits`, default `3`; `0` disables). Step logs are written even on timeout/early abort; inspect `logs/<repo>-<label>.log` and raise the role timeout only if the model legitimately needs longer.
- **Queue/state drift (task pending in queue but still marked blocked in state, missing blocked/completed entries, or orphaned `in_progress`):** Run `python3 runner.py --reconcile` (dry-run report, no proxy/LLM) to inspect conflicts shown by `preview.py`/`./status.sh`, then stop the runner and run `python3 runner.py --reconcile --apply` to repair them using the deterministic rules above.
- **Another runner instance holds `state/runner.lock`:** Check `./status.sh` and `ps aux | grep runner.py` before deleting anything.
- **Discovery repeats a task:** `discover.py` deduplicates against `queues/<project>.json`, `state.json` `completed`/`blocked`, and IDs suggested within the same run. If the model returns an already-known `task_id`, `discover.py` stops early and logs `skip: orchestrator returned already-known task_id`.
- **Re-running a previously completed/blocked `task_id`:** Remove its entry from `completed`/`blocked` in `state/state.json` or give the queue item a new `task_id`.
