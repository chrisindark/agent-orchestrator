# Agent Orchestrator Documentation

This directory is the detailed reference for Agent Orchestrator (TokenRouter Orchestrator). The root [`README.md`](../README.md) is the quick-start; these documents cover architecture, configuration, day-to-day workflows, boundaries, and design decisions.

| Document | What it covers |
| :--- | :--- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Components, execution flow, proxy internals, task selection modes, locking/crash recovery, and git/secret guardrails. |
| [CONFIGURATION.md](CONFIGURATION.md) | Complete reference for `.env` / environment variables, `projects.json`, `queues/<project>.json`, and `GET /health`. |
| [USAGE.md](USAGE.md) | Prerequisites, first-time setup, CLI reference (`preview.py`, `discover.py`, `runner.py`, `start.sh`/`stop.sh`/`status.sh`), solo-dev workflow, and troubleshooting. |
| [limitations.md](limitations.md) | Intentional boundaries, operational caveats, and known gaps. |
| [adr/README.md](adr/README.md) | Architectural Decision Records explaining the proxy, queue-only default, manual discovery, and safety guardrails. |

## Fast Orientation

- **Proxy:** `proxy.py` — FastAPI server on `127.0.0.1:47821` handling serialization, retries, `ENFORCE_FREE_ONLY`, and token usage tracking.
- **Runner:** `runner.py` — FIFO queue loop (`ao-coder` → deterministic `test_cmd` → `ao-reviewer` → `git_push_staging.sh`) with `state/runner.lock` and startup recovery.
- **Manual discovery:** `discover.py` — read-only `ao-orchestrator` task finder with optional `--enqueue` into `queues/<project>.json`.
- **Preview:** `preview.py` — zero-LLM queue and git-state summary.
- **Git guard:** `git_push_staging.sh` — branch check, blocked sensitive files, regex secret scan, rebase-only push to `origin/staging`.
- **Lifecycle:** `start.sh`, `stop.sh`, and `status.sh`.
- **Bundled agent prompts:** `agents/ao-{orchestrator,coder,reviewer}.md` (copy to `~/.config/opencode/agents/`).
