# ADR 0002: Queue-Only Default & Manual Discovery

## Status
Accepted (2026-12-31)

## Context
Originally, when a project's FIFO queue (`queues/<project>.json`) ran empty, `runner.py` automatically fell back to invoking `ao-orchestrator` on the repository's roadmap and codebase. Because `ao-orchestrator` was instructed to pick any small task (including missing unit tests, lint fixes, or small slices), it kept finding work indefinitely and pushing commits straight onto `origin/staging`.

For a solo developer reviewing `staging -> master` PRs, that caused:
- Rapidly growing PR diffs filled with unrequested micro-commits (e.g., 16+ test commits on `echo-gate` in a single morning).
- Moving-target PR reviews where new commits landed on `staging` while earlier ones were still being reviewed.
- `idle_none` caching rarely engaging because each approved commit changed `HEAD` and the orchestrator seldom returned `NONE`.

## Decision
1. **Default `runner.py` to queue-only mode (`"queue_only": true`).** When a project's FIFO queue has no pending tasks, `runner.py` does not invoke `ao-orchestrator`. It records `last_status: "idle_queue_empty"`, returns `"idle"`, and triggers the existing one-shot macOS notification once all enabled repos are idle.
2. **Allow explicit opt-in fallback** via `"queue_only": false` globally or per project in `projects.json`, preserving the existing `idle_none` HEAD/planning-doc caching behavior for users who want continuous discovery.
3. **Move on-demand discovery into a dedicated script (`discover.py`).** It invokes `ao-orchestrator` read-only against target repos, deduplicates suggestions against existing queue entries, completed/blocked history, and IDs already suggested in the same run, and never edits repositories or pushes git branches.
4. **Support opt-in enqueueing (`--enqueue`).** Users inspect discovery output first (default dry/read-only mode) or append suggestions to `queues/<project>.json` with `status: "pending"` and `source: "discovery"` so they can trim or reorder items before `runner.py` executes them.

## Consequences
- `staging` stops receiving unsolicited commits once a developer's queued features/fixes are done.
- Roadmap discovery remains available anytime as a controlled, review-first step (`discover.py --project <name>`).
- Developers who run with `queue_only: false` accept ongoing diff accumulation unless they pause the runner during review sessions.
