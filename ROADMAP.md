# Development Roadmap

This roadmap tracks follow-up work for Agent Orchestrator. Items below are
gaps or extensions of the current implementation; existing behavior is listed
first so future changes do not recreate it.

## Already in place

- Per-model 429 cooldowns for fail-fast providers, `Retry-After` handling,
  exponential backoff with jitter, and fast rejection while a model cools down.
- Runner-side persisted model cooldowns, fallback rotation, and bounded
  wait-and-retry for rate-limited model chains.
- `architecture` task routing restricted to `architecture_tier_models`; tasks
  remain pending when that allowlist is unavailable. The current tier names
  are `architecture` and `small`, rather than `high`/`medium`/`low`.
- A bounded coder, test, and reviewer loop (`max_review_rounds`, default 3),
  optional file/line scope limits, interrupted-task stash recovery, proxy
  provider/model health and counters, and queue previews.

## Planned

### 1. Scheduling and model routing

- **Persist proxy cooldown state across restarts.** Reconcile proxy-level
  per-provider/model cooldowns with runner state so a restart does not send a
  known rate-limited model straight back upstream. Store portable deadlines,
  expire old entries, and preserve `Retry-After` as the source of the deadline
  when supplied.
- **Use provider quota headers before a 429.** Capture supported
  `x-ratelimit-remaining-*` and `x-ratelimit-reset-*` response headers for
  Groq and OpenRouter, expose the latest values in health output, and make
  fallback decisions when safe thresholds are reached.
- **Keep quality tiers strict across routing boundaries.** Carry task tier
  metadata through the runner/proxy request path and ensure a strong-tier task
  only uses its approved strong-model set. If none is available, defer it with
  a clear `503`/deferred result instead of silently dropping to a weaker
  model. Align this with the existing `architecture` allowlist rather than
  introducing a second conflicting tier policy.
- **Keep model choice stable within a task attempt.** Record the selected
  model or approved model family for the attempt and reuse it for coder repair
  rounds when available; only switch according to an explicit fallback rule.

### 2. Queue and task failure handling

- **Let eligible work pass deferred tasks.** Add a persisted `not_before` or
  deferred status for tasks waiting on unavailable tier models. Queue selection
  should continue to later eligible tasks (including lower-tier work) while
  preserving FIFO order among tasks that are ready at the same tier/priority.
- **Escalate retries after quality-gate failure.** Track models used and
  rejected for each task attempt. When a fallback model produces a failing
  test or reviewer rejection, retain the exact test output and diff context
  and route the next attempt to a stronger eligible model once available.
- **Isolate task edits in temporary Git worktrees.** Run each task in its own
  worktree and integrate it into the configured branch only after tests,
  review, and git guards pass. Ensure startup recovery removes or resumes
  orphaned worktrees safely and never discards user changes.
- **Make task budgets explicit.** Keep the existing retry-round cap and add a
  practical default changed-lines budget (currently optional and disabled by
  default). Pause and report tasks that exceed either budget, with per-task
  overrides where needed.

### 3. Health, prompts, and guard reporting

- **Show a unified live operating view.** Extend `/health` and `preview.sh`
  with model readiness/cooldown or quota-exhausted state, daily token/request
  usage, and queued/deferred counts by tier. Keep proxy and runner state
  ownership clear and avoid exposing credentials.
- **Order prompts for provider prefix caching.** Keep stable system prompts,
  repository summaries, and task instructions at the beginning of each
  request; append changing diffs and test logs after that stable prefix.
- **Classify git guard failures.** Distinguish secret-scan or sensitive-path
  blocks from transient push/network and rebase failures. Quarantine and
  surface secret-scan blocks immediately; retry only failures that are safe
  to retry.

