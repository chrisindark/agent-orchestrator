# Architecture

Agent Orchestrator is a local, single-host automation loop that executes queued coding tasks across one or more git repositories on each repo's `staging` branch. By default (`max_parallel_repos: 1`) it processes one repo/task at a time; setting `max_parallel_repos > 1` (or `0` for all enabled) runs one FIFO worker per repo so multiple repos progress in parallel while tasks inside each repo stay strictly serial. It pairs a persistent Python runner with a serialized local OpenAI-compatible retry proxy so free-tier rate limits (`HTTP 429`) wait patiently instead of aborting work.

## System Components

| Component | Role |
| :--- | :--- |
| `proxy.py` | Local FastAPI OpenAI-compatible proxy (`http://127.0.0.1:47821/v1`). Serializes upstream calls with per-account `asyncio.Lock` leases (held through the full streaming body), enforces minimum spacing and `-free` model guard, retries transient failures with backoff/jitter, tracks token usage (streaming SSE & JSON), and serves `GET /health`. |
| `runner.py` | Persistent FIFO task loop (`Queue → Coder → Test Gate → Reviewer → Git Push`). Holds `state/runner.lock` (one runner process; optional per-repo workers are threads in that process), tracks state in `state/state.json`, performs crash recovery, handles graceful shutdown via `state/stop.requested`/signals, enforces pre-flight guards, watches all resolved queue locations for idle wake-up, rotates/prunes logs, and sends a one-shot desktop notification (`osascript` / `notify-send`) on busy → idle. When `max_parallel_repos > 1` (or `0`), runs one strictly FIFO worker thread per enabled repo coordinated by `RunCoordinator`. |
| `discover.py` (via `./plan.sh`) | Standalone, manual task discovery/planning script. Runs `ao-orchestrator` read-only against target repos (roadmap/milestones, AGENTS.md, commits, history), deduplicates proposals against queues/history, tags them with a tier (`architecture`/`small`), prints candidate tasks, and optionally appends them as `pending` via `--enqueue` (`./plan.sh` adds `--enqueue` by default; `--dry-run` previews only). Never edits repos or pushes git. |
| `preview.py` (via `./preview.sh`) | Zero-LLM queue inspector showing pending FIFO items (incl. `[tier:...]` tags), git status, and next action per project. Optionally supports `--discover` for a single read-only preview on empty queues. |
| `git_push_staging.sh` | Deterministic commit and push guard. Enforces branch check, remote existence, blocked secret/local-agent file list, staged diff secret regex scan, `git pull --rebase`, and no force-push. Reports structured `[git-guard] RESULT:` lines and distinct exit codes (`3` no changes, `4` push-pending, `5` rebase conflict); supports `--push-only` to retry pull/rebase+push for an existing local commit without recommitting. |
| `start.sh` / `stop.sh` / `status.sh` | Background lifecycle scripts managing `proxy.py` (via `.venv/bin/uvicorn`) and a watchdog loop restarting `runner.py` if it exits unexpectedly without `state/stop.requested` or exit code `10` (`max_tasks_per_run` reached). `start.sh` runs the watchdog's `runner.py` with `.venv/bin/python` when present. |
| `preview.sh` / `runner.sh` / `plan.sh` / `logs.sh` | Canonical bash operator entrypoints (thin wrappers over `preview.py`/`runner.py`/`discover.py` using `.venv/bin/python` when present; `logs.sh` tails `runner.log`+`proxy.log`+`watchdog.log` together). Every script supports `-h`/`--help` with its flag list; wrappers append the underlying Python `--help`. |
| `ao-orchestrator`, `ao-coder`, `ao-reviewer` | Bundled OpenCode agent templates in `agents/` (copied to `~/.config/opencode/agents/`). |

## Execution Flow

```text
  queues/<project>.json (FIFO)           discover.py (manual, read-only)
              │                                    │ (--enqueue)
              ▼                                    ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ runner.py (single instance, state/runner.lock)                      │
  │                                                                     │
  │  1. Verify repo exists, branch == expected, clean worktree          │
  │  2. Pop first pending task not in completed/blocked                 │
  │     (if empty & queue_only=true -> idle_queue_empty + notify once)  │
  │  3. Loop round = 1..max_review_rounds (default 3):                  │
  │       ao-coder     ──► edits worktree only (never commits/pushes)   │
  │       test_cmd     ──► deterministic shell gate (600s timeout)      │
  │       ao-reviewer  ──► read-only git diff review -> JSON verdict    │
  │         • CHANGES_REQUESTED -> feed issues back into next round     │
  │         • APPROVED          -> git_push_staging.sh -> origin/staging│
  │             └─ optional open_pr: ensure PR via gh pr view/create    │
  │             └─ optional wait_for_ci: poll gh pr checks; failure     │
  │                feeds back into next round, timeout blocks w/ pr_url │
  │  4. Exhausted rounds -> save logs/*.patch + git stash -u + blocked  │
  └─────────────────────────────┬───────────────────────────────────────┘
                                │ opencode run -m <model>
                                ▼
  ┌─────────────────────────────────────────────────────────────────────┐
  │ proxy.py (127.0.0.1:47821)                                          │
  │  • ENFORCE_FREE_ONLY=1 check (rejects non-"-free" models with 403)  │
  │  • Per-key asyncio.Lock lease + MIN_INTERVAL_SEC spacing            │
  │  • Retry 408/429/500/502/503/504 + httpx.HTTPError w/ backoff       │
  │  • Fail fast on 400/401/403/404/422                                 │
  │  • GET /health metrics & token usage tracking                       │
  └─────────────────────────────────────────────────────────────────────┘
```

## Per-Repo Parallel Workers

- **Resolution:** `resolve_max_parallel_repos(cfg, cli_override, enabled_count)` reads `--max-parallel-repos` first, then `projects.json`'s `max_parallel_repos` (default `1`). Negative values fall back to `1`; `0` resolves to all enabled projects; values above the enabled count are clamped to the enabled count. `max_parallel_repos=1` keeps the original sequential loop.
- **One FIFO worker per repo:** With an effective value `> 1`, `runner.py` starts one persistent worker thread per enabled project and caps concurrently active repo cycles with a `RunCoordinator` semaphore (`max_concurrency = effective_parallel`). Each worker runs only its own project's `run_project_cycle`, so tasks within a repo execute strictly one at a time in FIFO order (no same-repo worktree or branch conflicts). Tasks in different repos overlap on `test_cmd`, edits, and git operations.
- **LLM serialization:** Parallel workers still share the single `proxy.py`, whose per-account key pool locks (one `asyncio.Lock` lease per key) serialize upstream LLM HTTP requests. A streaming response keeps its key's lease until the body completes, errors, or is cancelled, so repo parallelism overlaps local work and waits, not simultaneous model calls on the same key.
- **Graceful stop:** Workers check the shared stop state (`state/stop.requested`/signals) between cycles, task pauses, and idle sleeps (idle waits poll stop state instead of sharing the single kqueue stop pipe across threads). An in-flight task finishes cleanly before its worker exits.
- **Bounded runs:** `RunCoordinator.acquire_task_slot()` reserves a task slot before dispatching a cycle so concurrent workers cannot overshoot `max_tasks_per_run`; only `done`/`blocked` outcomes consume a slot, while `idle`/`skip` cycles release it. Reaching the limit sets `limit_reached`, stops dispatch, and exits with status `10` (`EXIT_MAX_TASKS`). The `--once` parallel path runs one pass per repo under a `ThreadPoolExecutor` and returns `10` if the limit was reached.
- **Busy → idle notification:** Each worker reports `busy`, `idle`, `guarded`, or `paused` to the coordinator. The desktop notification fires once only after every enabled repo is `idle` (and only if `idle_notified` is false); any processed `done`/`blocked` task re-arms `idle_notified` for the next busy → idle transition.

## Task Selection Modes

1. **Exact FIFO queue first (all modes):** `runner.py` checks `tasks_file` (if set in `projects.json`), else `queues/<project>.json` (or `queues_dir`), else `<repo>/tasks.json`. It pops the first entry with `status: "pending"` whose slugified `task_id` is not in `completed` or `blocked`.
2. **Queue-only mode (`"queue_only": true`, default):** When no pending tasks remain, `runner.py` records `last_status: "idle_queue_empty"`, skips calling `ao-orchestrator`, and waits until a new `pending` entry is added.
3. **Optional roadmap fallback (`"queue_only": false`):** Only when explicitly disabled, `runner.py` calls `ao-orchestrator` on empty queues. If it returns `{"action": "NONE"}`, `runner.py` caches `idle_head` (commit SHA), `idle_docs_sig` (SHA-256 of size/mtime across `ROADMAP.md`, `roadmap.md`, `PRIORITIES.md`, `priorities.md`, `TODO.md`, `TASKS.md`), and `idle_since`, skipping further calls until `HEAD` or planning docs change, `idle_recheck_sec` elapses, a queue item is added, or `--force-orchestrator` is passed.

## Pre-Flight Guards, Queue Watching & Logging

- **Pre-flight guards (`check_preflight_guards`):** Checked before each pass and between projects (with shared state refreshed from disk under `state.lock` first). Guards pause when free disk drops below `min_free_disk_pct` on the orchestrator directory or any enabled project repo (unreadable paths skipped), when `pause_on_battery` is enabled and the host is on battery (macOS `pmset`; Linux sysfs `power_supply` including USB/Wireless online supplies), or when `max_calls_per_day` is reached. Guard pauses re-check every 60s and wake immediately on stop signal/sentinel. With `--once`, an active guard exits with status `1` and runs no tasks. An in-flight task may finish slightly above `max_calls_per_day`.
- **Queue watching (`wait_for_queue_or_stop`):** Idle waits watch the global `queues_dir`, each project's `tasks_file`, `<queues_dir>/<project>.json`, `<repo>/tasks.json`, and `state/`. On macOS/BSD, `kqueue` watches parent directories plus a self-pipe for SIGTERM/SIGINT wake-up; on Linux/other platforms, `Event.wait` polls every 1s. Idle log lines and repeated guard/disk log lines are rate-limited by `idle_log_interval_sec` (guard reasons normalized by kind).
- **Log rotation & retention:** `log()` appends under an exclusive `logs/runner.log.lock` (`fcntl.flock`) and rotates `runner.log` at 5 MB × 3 backups, so `runner.py`, `discover.py`, and `--prune-logs` can share the file safely. Per-step logs and `.patch` files older than `log_retention_days` are pruned at startup and every 24h while the main loop is active; core logs (`runner.log*`, `proxy.log*`, `watchdog.log*`) are preserved. `AO_NO_STDOUT_LOG=1` suppresses stdout echo (used by `start.sh` so lines are not duplicated into `watchdog.log`).
- **Bounded runs:** `max_tasks_per_run`/`--max-tasks` exits cleanly with status `10` (`EXIT_MAX_TASKS`) after N `done`/`blocked` outcomes (reserved per cycle so parallel workers cannot overshoot); `start.sh` recognizes `10` and stops the watchdog instead of restarting. In parallel mode, `--once` runs one pass per enabled repo and returns `10` when the limit is reached.

## Optional PR & CI Feedback Loop

Disabled by default (`open_pr: false`, `wait_for_ci: false`), so existing push-only workflows are unchanged. Options resolve with task > project > global precedence (`open_pr`, `wait_for_ci`, `ci_timeout_sec` default `900`, `ci_poll_sec` default `30`).

- `ensure_pull_request(repo, head_branch, base_branch, title, body)` runs after `git_push_staging.sh` succeeds only when `open_pr` is true, `target_branch != base_branch`, and `target_branch` is not in `PROTECTED_BRANCHES`. It refuses same/protected branches, reuses an existing PR via `gh pr view`, creates one via `gh pr create`, and skips cleanly with a warning if `gh` is missing or unauthenticated.
- `poll_pr_checks(repo, pr_url_or_branch, timeout_sec, poll_sec)` runs when `wait_for_ci` is also true, querying `gh pr checks --json` and returning `('passed'|'failed'|'timeout'|'unavailable', detail)` with failure details truncated for logs/prompts.
- On `failed` with rounds remaining, the CI failure summary is appended to `review_issues` and the loop continues to the next `ao-coder` round. On `passed`/`unavailable`, the task completes as `done` with `ci_status` recorded; `timeout` or exhausted rounds mark the task `blocked` with `pr_url` preserved in both state and queue metadata for inspection. `pr_url` is stored in completed/queue metadata whenever PR creation was attempted.

## Local Proxy Internals (`proxy.py`)

- **Serialization & key pool:** Each configured API key has its own `asyncio.Lock`, spacing timestamp, and account-level 429 cooldown (`KEY_POOLS`). A single key therefore serializes all upstream requests with at least `MIN_INTERVAL_SEC` spacing; multiple keys for the same provider (`<PREFIX>_API_KEY` + `<PREFIX>_API_KEY_2`/`_3` or `<PREFIX>_API_KEYS`, for `TOKENROUTER_`/`OPENROUTER_`/`GROQ_`) form a pool that round-robins and fails over after a 429, allowing up to one in-flight request **per account** concurrently — this is how parallel repo workers use separate free-tier rate-limit buckets. Key selection honors `cooldown_until` for both single- and multi-key pools and never dispatches to a key whose cooldown is still active: when every key is cooling, patient TokenRouter waits for the earliest expiry only if it is within `MAX_WAIT_SEC` (otherwise returning 503 `proxy_provider_cooldown`), while fail-fast OpenRouter/Groq immediately returns 429 `proxy_provider_cooldown` with `Retry-After` (recording the per-model cooldown) instead of sleeping or sending a guaranteed 429 upstream. A 429 that hits `MAX_ATTEMPTS` also records the key cooldown before the 503 `proxy_max_attempts` response. The per-key lock is acquired as an explicit lease before the upstream send: non-streaming attempts (and streaming attempts that fail before body streaming begins) release it at the end of the attempt, while a successful streaming response transfers the lease to a response wrapper (`LeasedStreamingResponse`) that keeps the key held for the entire SSE body and releases it exactly once on normal completion, upstream stream error, client disconnect/cancellation, or abort/close before the first body chunk is pulled — cleanup lives in the response's guaranteed finalizer, not only in the body generator's `finally`, because Starlette's `StreamingResponse` may never start or close the body iterator. Global `stats['in_flight']` and `/health` per-key `in_flight` therefore reflect active streaming bodies, not just header delivery. For patient TokenRouter retries, backoff sleeps outside the key lock; for fail-fast OpenRouter/Groq, the proxy rotates through every healthy pool key within the same incoming request and only returns 429 (setting the per-model cooldown) once all accounts are exhausted. `/health` reports masked per-key state, and request logs carry `key=#n/total` plus the extracted `task=` id.
- **Retry policy:** Retries HTTP `{408, 429, 500, 502, 503, 504}` and `httpx.HTTPError`. Honors numeric `Retry-After` headers clamped to `[1.0, MAX_WAIT_SEC]`; otherwise uses exponential backoff (`BACKOFF_BASE_SEC * 2**min(attempt, BACKOFF_MAX_EXPONENT)`) with symmetric jitter (`±JITTER_RATIO`), clamped to `[0.5, MAX_WAIT_SEC]`. `MAX_ATTEMPTS=0` retries indefinitely; a positive value returns HTTP `503` (`type: "proxy_max_attempts"`) once reached.
- **Usage & tool logging:** Parses JSON request metadata (`stream`, `model`, tool names, and the coder/reviewer `TASK ID` via `extract_task_id`) and logs unique tool sets once. Every `REQUEST`/`OK`/`RETRY`/`COOLDOWN`/`KEY-FAILOVER` line carries `task=<task_id>` (when present in the prompt) and `key=#<n>/<total>(<masked>)`, so a tail of `logs/proxy.log` shows exactly which task/account served each call; map `task_id` to a project via the `[<project>] ... for <label>` lines in `logs/runner.log`. Extracts token usage (`input`, `cache_read`, `output`, `reasoning`, `total`) from both non-streaming JSON and streaming SSE `data:` chunks, separating cached prompt tokens from uncached input when OpenAI/DeepSeek report `prompt_tokens` inclusively.
- **Multi-provider routing & per-model hard-429 cooldowns:**
  - `/v1/{path}` routes to `tokenrouter` (patient retry loop, `fail_fast_429=False`).
  - `/providers/{provider}/v1/{path}` supports `tokenrouter`, `openrouter`, and `groq`.
  - `openrouter` and `groq` run with `fail_fast_429=True`: on HTTP `429`, `proxy.py` records `model_cooldowns[model] = now + Retry-After (or PROVIDER_COOLDOWN_SEC)` and returns `429` (`type: "proxy_provider_cooldown"`) immediately so callers fall back without blocking. Subsequent calls **for that model** short-circuit with `429`; sibling models on the same provider still reach upstream. `/health` exposes per-model remaining cooldowns plus `cooldown_remaining_sec` as the longest active.
- **Fallback chain, cooldowns, wait-and-retry, task tiers & budget:** In `runner.py`, `pick_models()` resolves the active role's primary model (`<role>_model` or `primary_model`, with per-project overrides) and fallback list, skips `opencode/*` fallbacks once `max_opencode_free_calls_per_day` is reached, skips any fallback currently in `state["model_cooldowns"]` (populated for `fallback_cooldown_sec` whenever a model fails with a rate-limit/429 error, primary included), and demotes a cooling-down primary behind healthy fallbacks instead of always trying it first. When every candidate for an invocation fails rate-limited, `invoke_opencode()` waits until the earliest candidate cooldown expires (capped by `rate_limit_wait_max_sec`) and retries the chain up to `rate_limit_retries` times. Queue tasks tagged `"tier": "architecture"` are further restricted to `architecture_tier_models` (role order preserved; smaller models never execute them — an all-cooled allowlist yields an empty chain that waits/pauses via `retry_later` with the task left `pending`); `"small"`/untagged tasks use the full chain. See ADR 0004.

## State, Locking & Crash Recovery

- **Runtime files (gitignored):**
  - `state/state.json` — per-project `completed`/`blocked` history, `active_task`, `last_status`, `idle_*` cache fields, `daily_usage`, `model_cooldowns`, and `idle_notified`. Written atomically via `.tmp` + `rename`; `save_state()` merges concurrent disk `daily_usage`/`model_cooldowns` and prunes expired cooldowns.
  - `state/history.jsonl` — append-only per-task analytics history written by `append_run_history()` under `state/history.jsonl.lock` (`fcntl.flock`), one compact JSON object per line for `done`/`blocked`/`retry_later` outcomes: `timestamp`, `project`, `task_id`, `source`, `branch`, `outcome`, `rounds`, `duration_sec`, `models_used`, `error`, `commit_msg`, `pushed`. Summarized by `summarize_history()` (skips blank/corrupt lines and reports per-project and overall outcome counts, average rounds/duration, and first-pass approval rate) and exposed via `runner.py --stats [--json]`, which needs neither the proxy nor `state/runner.lock`.
  - `state/history.jsonl.lock` — exclusive lock serializing history appends across processes.
  - `state/state.lock` — exclusive `fcntl.flock` serializing read-modify-write updates to `state/state.json` so concurrent `discover.py` and `runner.py` runs cannot overwrite each other's updates.
  - `<queue>.json.lock` (e.g. `queues/<project>.json.lock`) — exclusive `fcntl.flock` (paired with an in-process per-path thread lock) serializing every queue read-modify-write across `runner.py` (atomic selection + `in_progress` claim, status updates, recovery, requeue), `discover.py --enqueue`, and `cleanup.sh` queue archiving. Every mutation re-reads the queue under the lock, preserves the optional `{"tasks": [...]}` wrapper and unknown fields, and updates entries by `task_id` rather than a numeric index captured at pop time so concurrent reordering/archiving cannot modify the wrong item. `cleanup.sh` and `discover.py` lock the exact `<queue>.lock` path used by `runner.py`. **Lock ordering (deadlock-free):** acquire `state_lock` before `queue_lock` (never the reverse); never acquire `queue_lock` while holding `_STATE_MEM_LOCK` (snapshot state IDs first); `queue_lock` is not reentrant; logger locks are leaf locks never held while acquiring state/queue locks.
  - `state/runner.lock` — exclusive non-blocking `fcntl.flock` preventing two `runner.py` processes from colliding (per-repo workers are threads inside the single locked runner process).
  - `state/stop.requested` — sentinel created by `stop.sh` for graceful exit between tasks/projects.
  - `logs/` — `proxy.log`, `runner.log` (+ `.1`–`.3` rotated backups and `runner.log.lock`), `watchdog.log`, per-step OpenCode logs (`<repo>-<label>.log`), and diff backups (`<repo>-blocked-<task_id>.patch`, `<repo>-interrupted-<task_id>-<timestamp>.patch`).
  - `proxy.pid` / `watchdog.pid` — PID files managed by `start.sh` / `stop.sh`.
- **Startup recovery (`recover_interrupted_state`):** After acquiring `state/runner.lock`, any `in_progress` queue item is guaranteed orphaned and is reconciled back to `done` (if in `completed`), `blocked` (if in `blocked`), or `pending` (`last_error: "interrupted_before_completion"`). If a project had an `active_task` recorded and its worktree is dirty on the expected branch (and `--allow-dirty` is false), `runner.py` saves `git diff` to `logs/` and runs `git stash push -u -m "ao-interrupted-<task_id>"` before clearing `active_task`. If `ao-coder` or `ao-reviewer` invocation fails (e.g., timeout or missing binary), its WIP is likewise stashed as `ao-interrupted-<task_id>`, the queue item is reset to `pending`, and `active_task` is cleared so the next retry can restore cleanly.

## Git & Secret Guardrails

1. `runner.py` skips any repo that is missing, not on its configured `branch` (default `staging`), or dirty (unless `--allow-dirty`).
2. `git_push_staging.sh` refuses to commit/push if:
   - current branch != `expected_branch`,
   - no `origin` remote is configured,
   - `git status --porcelain -z --untracked-files=all` matches `.env`/`.env.*` (except `.env.example`, `.env.sample`, `.env.template`), `credentials`, `id_rsa`, `id_ed25519`, `.pem`, `.key`, `.claude/`, or `.repowise/` (rename origin paths, quoted/spaced paths, and files inside untracked directories are all inspected),
   - staged diff matches a non-empty `TOKENROUTER_API_KEY=...`/`TOKENROUTER_API_KEY: ...` assignment, `sk-[A-Za-z0-9]{24,}`, `ghp_[A-Za-z0-9]{30,}`, or `AKIA[0-9A-Z]{16}`,
   - `git pull --rebase origin <branch>` hits a conflict (aborts rebase and keeps the commit locally; never force-pushes).
   - commit succeeded but pull/rebase (non-conflict) or push fails: exits `4` (`push_pending`) and emits `[git-guard] RESULT: {"status":"push_pending",...}`; conflicts exit `5` (`rebase_conflict`). `runner.py` preserves the task as `pending` with `push_pending` metadata (task id, branch, local commit hash, last error) and retries via `--push-only` without rerunning `ao-coder` (bounded attempts/backoff); conflicts or exhausted retries block with actionable metadata. Hook feedback, `no_changes_to_commit`, and secret/safety refusals are unchanged.
3. `git_push_staging.sh` stages all changes via `git add -A` only after those checks pass.
