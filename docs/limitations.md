# Limitations & Known Boundaries

This document lists intentional constraints and known gaps so users and agents do not assume capabilities that do not exist yet.

## Architectural Boundaries

- **Single-host, single-request throughput:** `proxy.py` holds one global `asyncio.Lock` and `runner.py` executes one task at a time via `state/runner.lock`. Parallel multi-repo execution is intentionally unsupported.
- **No automated PR creation / merge sequencing:** Tasks push directly to their configured branch (project default `staging`, or per-task `"branch"`). Ordering of PR review and merging is coordinated through queue planning between the developer and orchestrator.
- **Same-model self-review:** `ao-reviewer` typically runs on the same model as `ao-coder` (unless configured otherwise). It catches concrete test/scope/diff mistakes inside a single task, but it is **not** a substitute for human architectural and PR review.
- **Heuristic secret scanning only:** `git_push_staging.sh` blocks a fixed list of filenames and four regex patterns (`TOKENROUTER_API_KEY`, `sk-...`, `ghp_...`, `AKIA...`). It does not run a full secret scanner like `gitleaks`.
- **Suffix-based free-model guard:** `ENFORCE_FREE_ONLY=1` checks `model.endswith(("-free", ":free"))` on `tokenrouter` and `openrouter`. Groq free-tier models do not carry a `-free` suffix, so Groq relies on your account's free-tier limit.
- **Agent templates require copying to OpenCode config:** Templates are now bundled in `agents/`, but OpenCode still loads them from `~/.config/opencode/agents/` (`cp agents/ao-*.md ~/.config/opencode/agents/`).

## Operational Caveats

- **macOS and Linux only:** Notifications use `osascript` on macOS and `notify-send` on Linux (skipped silently on headless servers). Windows is intentionally unsupported.
- **In-memory `proxy.py` metrics & provider cooldowns:** Token totals, retry counters, and `proxy.py` cooldown deadlines reset when `proxy.py` restarts. (`runner.py` fallback `model_cooldowns` are persisted in `state/state.json`.)
- **Self-test suite queued, not yet executed:** Tasks for a stdlib `unittest` suite live in `queues/agent-orchestrator.json` (on branch `test/self-suite`) for `agent-orchestrator` to run against itself once uncommitted WIP is committed and `enabled` is set to `true`.
- **`--force-orchestrator` in queue-only mode:** When `queue_only` is `true` (default), `runner.py` ignores `--force-orchestrator`; use `discover.py` for manual discovery instead.
- **`git add -A` in `git_push_staging.sh`:** Any untracked non-blocked files inside the repo when a task is approved will be staged and committed. Keep worktrees clean and `.gitignore` accurate.
