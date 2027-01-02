# Agent Orchestrator Documentation

This directory is the detailed reference for Agent Orchestrator (TokenRouter Orchestrator). The root [`README.md`](../README.md) is the quick-start; these documents cover architecture, configuration, day-to-day workflows, boundaries, and design decisions.

| Document | What it covers |
| :--- | :--- |
| [ARCHITECTURE.md](ARCHITECTURE.md) | Components, execution flow, proxy internals, task selection modes, locking/crash recovery, and git/secret guardrails. |
| [CONFIGURATION.md](CONFIGURATION.md) | Complete reference for `.env` / environment variables, `projects.json`, `queues/<project>.json`, and `GET /health`. |
| [USAGE.md](USAGE.md) | Prerequisites, first-time setup, CLI reference (`start.sh`/`stop.sh`/`status.sh`, `preview.sh`, `plan.sh`, `runner.sh`, `logs.sh`, `cleanup.sh` — every script supports `-h`/`--help`), solo-dev workflow, and troubleshooting. |
| [limitations.md](limitations.md) | Intentional boundaries, operational caveats, and known gaps. |
| [../ROADMAP.md](../ROADMAP.md) | Planned development work and safeguards already in place. |
| [adr/README.md](adr/README.md) | Architectural Decision Records explaining the proxy, queue-only default, manual discovery, task tiers, key pools, and safety guardrails. |

## Fast Orientation

- **Proxy:** `proxy.py` — FastAPI server on `127.0.0.1:47821` handling per-account key-pool leases (held through streaming), per-provider adaptive spacing, retries, `ENFORCE_FREE_ONLY`, and token usage tracking.
- **Runner:** `runner.py` — FIFO queue loop (`ao-coder` → deterministic `test_cmd` → `ao-reviewer` → `git_push_staging.sh`) with `state/runner.lock` and startup recovery.
- **Manual planning:** `./plan.sh` (wrapping `discover.py`) — read-only `ao-orchestrator` reads roadmap/milestones and enqueues tier-tagged tasks into `queues/<project>.json` (`--dry-run` to preview only).
- **Preview:** `./preview.sh` — zero-LLM queue (incl. `[tier:...]`) and git-state summary.
- **Live logs:** `./logs.sh` — tails runner/proxy/watchdog logs in one terminal.
- **Git guard:** `git_push_staging.sh` — branch check, blocked sensitive files, regex secret scan, rebase-only push to `origin/staging`.
- **Lifecycle:** `start.sh`, `stop.sh`, and `status.sh`.
- **Bundled agent prompts:** `agents/ao-{orchestrator,coder,reviewer}.md` (copy to `~/.config/opencode/agents/`).
