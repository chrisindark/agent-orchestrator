# Agent Orchestrator (TokenRouter Orchestrator)

Local **Queue → Coder → Test Gate → Reviewer → Git Push (`staging`)** loop backed by a key-pooled queueing & retry proxy (`proxy.py`) with per-provider adaptive spacing so free-tier `HTTP 429` and transient errors wait patiently instead of aborting tasks. It runs sequentially by default (`max_parallel_repos: 1`) and can opt into **one FIFO worker per repo** (`max_parallel_repos > 1` or `0`) so multiple repos progress in parallel while tasks inside any single repo stay strictly serial.

By default, it runs in **queue-only mode** (`"queue_only": true`) so `staging` only receives tasks you explicitly put in `queues/<project>.json`. Roadmap/codebase planning lives in a separate manual command (`./plan.sh`, wrapping `discover.py`) that reads each project's roadmap/milestones and enqueues pending tasks without ever editing repos or pushing commits.

```text
queues/<project>.json (FIFO)  ◄── discover.py --enqueue (manual, read-only)
            │
            ▼
        runner.py ──► ao-coder ──► test_cmd ──► ao-reviewer ──► git_push_staging.sh
            │                                                       │
            ▼                                                       ▼
  proxy.py (127.0.0.1:47821)                                 origin/staging
  • per-key asyncio.Lock leases (streaming) + adaptive spacing
  • ENFORCE_FREE_ONLY=1 guard + token usage /health
```

## Quick Start

```bash
# 1. Create virtualenv and install pinned proxy deps
python3 -m venv .venv   # uv users: uv venv --python 3.13 .venv (uv venvs ship without pip)
.venv/bin/python -m pip install -r requirements.txt   # uv venvs: uv pip install --python .venv/bin/python -r requirements.txt

# 2. Configure API key and target repositories
cp .env.example .env                    # set TOKENROUTER_API_KEY
cp projects.example.json projects.json  # set repo paths, branch, test_cmd, enabled

# 3. Start the shared OpenCode background service (used by default when opencode_standalone=false)
opencode service start

# 4. Queue a task for a project
cp queues/_template.json queues/my-project.json

# 5. Preview & dry-run (0 LLM calls)
./preview.sh
./runner.sh --dry-run

# 6. Start background proxy + watchdog loop
./start.sh
./status.sh
```

> Works on **macOS and Linux** (Windows is unsupported). Copy the bundled agent templates once with `cp agents/ao-*.md ~/.config/opencode/agents/`. `OPENCODE_BIN` is auto-detected from `PATH` (falling back to `~/.opencode/bin/opencode`). See [docs/USAGE.md](docs/USAGE.md) for full setup and troubleshooting.

## Common Commands

```bash
# Inspect queues & next action (0 LLM calls)
./preview.sh
./preview.sh --all
./preview.sh --hygiene          # Read-only leftover ao stashes / extra local branches audit
./preview.sh --hygiene --json

# Plan tasks from roadmap/milestones with ao-orchestrator and enqueue them as pending
# (read-only on repos, never pushes; requires the proxy from ./start.sh)
./plan.sh --project echo-gate
./plan.sh --project echo-gate --count 3
./plan.sh --project echo-gate --dry-run   # preview suggestions only; do not enqueue

# Run a single pass without committing/pushing
./runner.sh --project echo-gate --once --no-push

# Opt into parallel repos (up to 2 concurrent repo workers; 0 = all enabled)
./runner.sh --max-parallel-repos 2

# Bounded run (stops cleanly and tells the watchdog to stop too; exit code 10)
./runner.sh --max-tasks 5
./runner.sh --prune-logs          # delete expired step logs/patches and exit

# Live logs (runner/proxy/watchdog interleaved; Ctrl-C stops)
./logs.sh
./logs.sh runner --lines 100
./logs.sh proxy --no-follow

# Lifecycle
./start.sh                    # start proxy + watchdog loop (passes extra args to runner.py)
./status.sh                   # concise status: proxy summary, PIDs, guard/workers, queue counts/conflicts, warnings
./status.sh --brief           # same concise view (explicit default)
./status.sh --json            # machine-readable report (same sections + raw proxy /health)
./stop.sh                     # graceful stop (finish active task, keep proxy running)
./stop.sh --force             # immediate stop (next start auto-recovers & stashes WIP)
./stop.sh --all               # graceful stop + stop proxy

# Manual maintenance (dry-run by default; pass --apply to delete/archive)
./cleanup.sh                  # report expired logs, old done queue items, OpenCode data, stash/branch audit
./cleanup.sh --apply --days 14
./cleanup.sh --skip-opencode --skip-audit
```

## CI / Verification

GitHub Actions ([`.github/workflows/ci.yml`](.github/workflows/ci.yml)) runs on pushes and pull requests to `master`/`staging`:

- **tests:** Python 3.11 syntax check (`py_compile`), shell syntax check (`bash -n`), stdlib `unittest` suite under `coverage`, a **>= 70% coverage gate**, `coverage.xml` + PR coverage summary comment.
- **secret-scan:** full-history `gitleaks` scan.

The only extra dev dependency is pinned `coverage` in `requirements-dev.txt`; runtime remains zero-dependency outside the proxy's existing requirements. Run the same checks locally:

```bash
.venv/bin/python -m pip install -r requirements-dev.txt
.venv/bin/python -m py_compile runner.py preview.py discover.py proxy.py tests/*.py
bash -n start.sh stop.sh git_push_staging.sh status.sh cleanup.sh
.venv/bin/python -m coverage run -m unittest discover -s tests -v
.venv/bin/python -m coverage report --fail-under=70 --show-missing
```

## Documentation

| Doc | Contents |
| :--- | :--- |
| [docs/README.md](docs/README.md) | Documentation index and fast orientation |
| [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) | System components, execution flow, proxy internals, locking, crash recovery, and git guardrails |
| [docs/CONFIGURATION.md](docs/CONFIGURATION.md) | Every `.env` var, `projects.json` option, queue task schema, and `GET /health` field |
| [docs/USAGE.md](docs/USAGE.md) | Setup guide, CLI reference, solo-dev workflow, and troubleshooting |
| [docs/limitations.md](docs/limitations.md) | Intentional boundaries, operational caveats, and known gaps |
| [docs/adr/README.md](docs/adr/README.md) | Architectural Decision Records (`0001`–`0005`) |

## Key Safety Features

- **Queue-only default (`queue_only: true`):** Stops at `idle_queue_empty` (with a one-shot macOS/Linux desktop banner) instead of churning unsolicited commits onto `staging`.
- **Per-task branch support:** Optional `"branch"` and `"base_branch"` fields per queue item (refuses protected branches `main`/`master`/`production`/`prod`) so reviews and merges can be sequenced by branch.
- **Deterministic test gate:** Runs each task/project's `test_cmd` before invoking `ao-reviewer`.
- **Optional per-role model routing:** Set `coder_model`, `reviewer_model`, and/or `orchestrator_model` (plus optional `<role>_fallback_models`) globally in `projects.json` or per project to run agents on different models; unset/empty keys fall back to `primary_model` / `fallback_models`, and the `opencode/*` daily cap and cooldowns still apply across all roles. See [docs/CONFIGURATION.md](docs/CONFIGURATION.md).
- **Git & secret guard (`git_push_staging.sh`):** Refuses wrong branches, blocked paths (`.env`, keys, `.claude/`, `.repowise/`; `.env.example`/`.env.sample`/`.env.template` templates are allowed), secret regex matches, and rebase conflicts; never force-pushes.
- **Optional per-repo parallel workers:** `max_parallel_repos` / `--max-parallel-repos` defaults to `1` (fully sequential). Setting `N > 1` runs up to `N` enabled repos concurrently, and `0` runs all enabled repos; each repo has one dedicated FIFO worker thread so same-repo tasks never overlap (no worktree conflicts). LLM HTTP calls serialize per configured account key through `proxy.py`'s key-pool leases (one `asyncio.Lock` per key, held for the full streaming response), with per-provider adaptive spacing; `test_cmd`, edits, and git steps overlap across repos.
- **Crash recovery & state locking:** Holds `state/runner.lock` for single-runner execution (workers are threads inside that one runner process), `state/state.lock` for concurrent `state.json` safety, and per-queue `<queue>.json.lock` files (paired with in-process locks) that serialize every queue read-modify-write across `runner.py`, `discover.py`, and `cleanup.sh` by `task_id`; reconciles orphaned `in_progress` items on startup, restores the default branch cleanly, saves `logs/*.patch`, and runs `git stash push -u` instead of losing WIP.
- **Free-tier guardrails, adaptive limits & multi-provider failover:** `proxy.py` blocks non-`-free`/`:free` model IDs on TokenRouter/OpenRouter (`ENFORCE_FREE_ONLY=1`), fails fast into **per-model** cooldown on hard `429` errors from optional OpenRouter/Groq providers (sibling models stay usable), uses per-provider adaptive spacing (`*_MIN_INTERVAL_SEC`, `ADAPTIVE_*`), and pools multiple account keys per provider (`<PREFIX>_API_KEY_2`/`_3` or `<PREFIX>_API_KEYS` for TokenRouter/OpenRouter/Groq) with per-key locks/cooldowns and in-request account rotation on 429, so parallel repo workers use separate rate-limit buckets. `runner.py` caps `opencode/*` fallback calls via `max_opencode_free_calls_per_day` (default `30`). A cooling-down primary is skipped while healthy fallbacks exist, proxy `/health` cooldowns are merged into runner state before model selection (short cached fetch, safe fallback when the proxy is unavailable), and when every candidate is rate-limited the invocation waits for the earliest cooldown to expire and retries (`rate_limit_retries` × `rate_limit_wait_max_sec`) instead of dying — see ADR 0004 and ADR 0005.
- **Per-role timeouts & early abort:** `coder_timeout_sec` (default `900`), `reviewer_timeout_sec` (default `300`), and `orchestrator_timeout_sec` (default `300`) bound each `opencode run` (explicit role key → explicit `opencode_timeout_sec` → role default), the whole subprocess group is killed on timeout, and repeated rate-limit/fail-fast output aborts early (`early_abort_rate_limit_hits`, default `3`) so the next fallback starts promptly.
- **Task tiers:** Queue tasks tagged `"tier": "architecture"` (architectural/refactoring/core-logic) execute only on `architecture_tier_models` and pause (`pending`/`retry_later`) when those models are exhausted — smaller models never rewrite core logic. `"small"` tasks (boilerplate/tests/formatting/simple fixes) use the full chain and may spill over to smaller models. `./plan.sh` tags suggestions automatically; untagged legacy tasks keep the unrestricted chain.
- **Bash entrypoints with `--help` everywhere:** `./start.sh`, `./stop.sh`, `./status.sh`, `./preview.sh`, `./plan.sh`, `./runner.sh`, `./logs.sh`, `./cleanup.sh` — each documents its flags via `-h`/`--help`.
- **Supervised lifecycle & bounded restarts:** `start.sh` runs a watchdog around `runner.py` with exponential restart backoff (base `30s`, cap `300s`) and bounded consecutive retries (`AO_WATCHDOG_MAX_RETRIES`, default `5`), exiting cleanly on `state/stop.requested`, exit `0`, or exit `10` (`max_tasks_per_run`). PID files are validated against process command lines and orphan watchdog/runner/proxy processes are discovered via `pgrep`.
- **Pre-flight guards & log hygiene:** pause work when free disk is below `min_free_disk_pct` (checked across the orchestrator and enabled project repos), optionally while on battery below `pause_on_battery_pct` (`pause_on_battery`), or once `max_calls_per_day` is reached. Core logs rotate at 5 MB × 3 backups (`runner.log` rename-rotated under `runner.log.lock`; `proxy.log`/`watchdog.log` copy-truncated in place under their own locks so open append handles stay valid) and per-step logs/patches are pruned by `log_retention_days`.
