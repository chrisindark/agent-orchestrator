# TokenRouter Orchestrator

Sequential **Queue/Orchestrator → Coder → Test Gate → Reviewer → Git Push (`staging`)** loop backed by a local queueing & retry proxy (`proxy.py`) so HTTP 429 and transient errors wait patiently instead of stopping work.

## Components

- `proxy.py` — Local OpenAI-compatible proxy on `http://127.0.0.1:47821/v1`:
  - Loads `TOKENROUTER_API_KEY` from `.env` (never committed).
  - Serializes requests (`asyncio.Lock`) + `MIN_INTERVAL_SEC` spacing (default `4.0s`).
  - Retries `408, 429, 500, 502, 503, 504` and network errors forever (`MAX_ATTEMPTS=0`) with exponential backoff + jitter honoring `Retry-After`.
  - Fails fast on `400/401/403/404/422`.
  - `ENFORCE_FREE_ONLY=1` guard blocks any model ID that does not end in `-free`.
  - Live metrics at `GET http://127.0.0.1:47821/health`.
- `~/.config/opencode/agents/tr-{orchestrator,coder,reviewer}.md` — Primary OpenCode agents.
- `projects.json` — Enabled/disabled repos, `staging` branch, test commands, model chain, `max_opencode_free_calls_per_day`, and `idle_recheck_sec`.
- `queues/<project>.json` — Optional **exact FIFO task queue** per project (copy format from `queues/_template.json`). Keeping queues here avoids polluting each repo's `git status`. You can also set `"tasks_file"` per project in `projects.json`, or place a `tasks.json` in a repo root.
- `preview.py` — Shows queued tasks and the exact next action per project **without calling any LLM** (pass `--discover` to query `tr-orchestrator` read-only on empty queues).
- `git_push_staging.sh` — Deterministic commit & push guard (refuses non-`staging` branches, blocks `.env`/secrets/keys/local agent files, never force-pushes).
- `runner.py` — Persistent task loop with state tracking (`state/state.json`), patch backups + `git stash -u` on blocked tasks, `idle_none` caching, one-shot macOS banner notifications on busy → idle, and logs (`logs/`).

## Task Selection & Idle Behavior

1. **Exact FIFO queue first:** If `queues/<project>.json` (or `tasks_file` / `<repo>/tasks.json`) has any `status: "pending"` item, `runner.py` pops the first one directly—zero LLM interpretation, exact order.
2. **Roadmap fallback:** Only when the queue is empty does `runner.py` invoke `tr-orchestrator` on the repo's roadmap/priorities docs.
3. **Zero pointless idle calls:** When `tr-orchestrator` returns `action: "NONE"`, `runner.py` records the repo's `HEAD` commit and planning-doc signature (`idle_head`, `idle_docs_sig`) and **skips calling `tr-orchestrator`** on later polls until:
   - you add a `pending` task to `queues/<project>.json`, or
   - a new commit lands on `HEAD`, or
   - a roadmap/priorities file changes, or
   - `idle_recheck_sec` elapses (default `0` = wait indefinitely), or
   - you pass `--force-orchestrator`.
4. **One-shot macOS notification:** On the transition from busy → idle (when no enabled repos have pending work), `runner.py` fires a single macOS notification banner and sets `idle_notified: true` in `state/state.json`. Completing a task resets it to `false`.

## Commands

```bash
# Preview task queues and next task for enabled repos (0 LLM calls)
python3 /Users/christopherpaul/projects/agent-orchestrator/preview.py

# Include disabled repos too
python3 /Users/christopherpaul/projects/agent-orchestrator/preview.py --all

# Preview what tr-orchestrator would pick on empty queues (read-only LLM call)
python3 /Users/christopherpaul/projects/agent-orchestrator/preview.py --discover

# Dry run check (no LLM calls)
python3 /Users/christopherpaul/projects/agent-orchestrator/runner.py --dry-run

# Single pass on one project without pushing (good first test)
python3 /Users/christopherpaul/projects/agent-orchestrator/runner.py --project echo-gate --once --no-push

# Force re-check of repos cached as idle_none
python3 /Users/christopherpaul/projects/agent-orchestrator/runner.py --force-orchestrator --once --no-push

# Start proxy + continuous watchdog loop in background
/Users/christopherpaul/projects/agent-orchestrator/start.sh

# Monitor health, active task, and logs
/Users/christopherpaul/projects/agent-orchestrator/status.sh

# Stop watchdog (keep proxy for OpenCode Desktop) / stop both
/Users/christopherpaul/projects/agent-orchestrator/stop.sh
/Users/christopherpaul/projects/agent-orchestrator/stop.sh --all
```

## Using with Antigravity & OpenCode Free Fallbacks

- **Antigravity (AGY):** Reserved for **zero-background-usage** planning and PR review so you don't burn AGY's 5-hour or weekly quota on continuous loops.
- **OpenCode Free fallbacks:** `opencode/deepseek-v4.1-flash-free` is capped at `max_opencode_free_calls_per_day` (default `30`) in `projects.json`.
