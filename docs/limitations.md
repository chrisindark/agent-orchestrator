# Limitations & Known Boundaries

This document lists intentional constraints and known gaps so users and agents do not assume capabilities that do not exist yet.

## Architectural Boundaries

- **Single-host, serialized LLM calls:** `proxy.py` holds one global `asyncio.Lock`, so at most one upstream LLM HTTP request is in flight at a time. Cross-repo parallelism is supported via `max_parallel_repos` / `--max-parallel-repos` (default `1`, sequential; `N > 1` runs up to `N` enabled repos concurrently; `0` runs all enabled), which overlaps `test_cmd`, edits, and git steps across repos while LLM calls still queue at the proxy. Same-repo task parallelism is intentionally unsupported: each repo has exactly one FIFO worker and tasks within a repo run strictly one at a time (no parallel git worktrees per task inside a repo).
- **No automated PR creation / merge sequencing:** Tasks push directly to their configured branch (project default `staging`, or per-task `"branch"`). Ordering of PR review and merging is coordinated through queue planning between the developer and orchestrator.
- **Same-model self-review:** `ao-reviewer` typically runs on the same model as `ao-coder` (unless configured otherwise). It catches concrete test/scope/diff mistakes inside a single task, but it is **not** a substitute for human architectural and PR review.
- **Heuristic secret scanning only:** `git_push_staging.sh` blocks a fixed list of filenames (allowing `.env.example`/`.env.sample`/`.env.template`) and four regex patterns (non-empty `TOKENROUTER_API_KEY=...`, `sk-...`, `ghp_...`, `AKIA...`). It does not run a full secret scanner like `gitleaks`.
- **Suffix-based free-model guard:** `ENFORCE_FREE_ONLY=1` checks `model.endswith(("-free", ":free"))` on `tokenrouter` and `openrouter`. Groq free-tier models do not carry a `-free` suffix, so Groq relies on your account's free-tier limit.
- **Agent templates require copying to OpenCode config:** Templates are now bundled in `agents/`, but OpenCode still loads them from `~/.config/opencode/agents/` (`cp agents/ao-*.md ~/.config/opencode/agents/`).

## Operational Caveats

- **macOS and Linux only:** Notifications use `osascript` on macOS and `notify-send` on Linux (skipped silently on headless servers). Windows is intentionally unsupported.
- **In-memory `proxy.py` metrics & provider cooldowns:** Token totals, retry counters, and `proxy.py` cooldown deadlines reset when `proxy.py` restarts. (`runner.py` fallback `model_cooldowns` are persisted in `state/state.json`.)
- **Expanded self-test suite queued:** Existing stdlib `unittest` coverage lives in `tests/test_proxy.py` and `tests/test_runner.py`; additional self-suite tasks are queued in `queues/agent-orchestrator.json` (task branch `test/self-suite`) for `agent-orchestrator` to run against itself.
- **`--force-orchestrator` in queue-only mode:** When `queue_only` is `true` (default), `runner.py` ignores `--force-orchestrator`; use `discover.py` for manual discovery instead.
- **`git add -A` in `git_push_staging.sh`:** Any untracked non-blocked files inside the repo when a task is approved will be staged and committed. Keep worktrees clean and `.gitignore` accurate.
- **Daily call cap granularity:** `max_calls_per_day` is checked before each execution cycle (and between projects/tasks after refreshing shared state from disk), not before every individual coder/reviewer invocation. A task already in progress can finish a few calls above the configured cap; with parallel repo workers, checks can pass concurrently before shared usage catches up, so overshoot can be up to the number of active workers.
- **Guard disk check scope:** `min_free_disk_pct` measures the filesystem containing the orchestrator directory and each enabled project repo (unreadable paths skipped). It does not separately measure OpenCode's `~/.local/share/opencode` cache or other volumes.
- **Shared OpenCode service dependency:** With the default `opencode_standalone: false`, `opencode run` depends on the background OpenCode service (`opencode service start`). If the service is not running, invocations fail until you start it or set `opencode_standalone: true`.
- **Bounded-run exit code:** `runner.py --max-tasks N` / `max_tasks_per_run` exits with status `10` (not `0`) so `start.sh`'s watchdog can distinguish intentional completion from a crash and stop cleanly. Direct callers should treat `10` as success. Parallel repo workers reserve task slots before dispatch so the limit is not overshot; `idle`/`skip` cycles do not consume slots.
- **Graceful stop and notifications with parallel workers:** `stop.requested`/signals are checked by each worker between cycles, task pauses, and idle sleeps, so an in-flight task finishes before its repo worker exits. The busy → idle desktop notification fires only once all enabled repos report idle (guarded/paused workers keep it from firing).
- **Queue watching fallback latency:** On Linux/other non-kqueue platforms, idle queue/lock-file watching polls every 1s (macOS/BSD uses kqueue events). Very brief create-and-delete queue edits shorter than the poll interval may be noticed only on the next sweep.
