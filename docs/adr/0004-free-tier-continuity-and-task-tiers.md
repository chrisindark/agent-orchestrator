# ADR 0004: Free-Tier Continuity & Task-Tier Routing

## Status
Accepted (2027-01-01)

## Context
This setup runs exclusively on free tiers (TokenRouter primary; OpenRouter, Groq,
and OpenCode free fallbacks). Measured on the local proxy log (1,227 successful
API requests), TokenRouter returned 429s often enough that ~49% of upstream
attempts were retries — token-free, but pure wall-clock burn. Three structural
problems compounded that:

- The proxy's fail-fast 429 cooldown was **per provider**, so one rate-limited
  OpenRouter model blocked every sibling OpenRouter model.
- `pick_models()` always tried the primary first, even while it was known to be
  cooling down, re-burning proxy retry time on every invocation.
- When a whole chain was rate-limited, the invocation failed immediately. The
  developer had to notice, wait, and manually restart — routinely missing the
  reset window and wasting free-tier availability.

Separately, mixing model families in one fallback chain creates a quality risk:
a small model that is fine for tests/boilerplate must never rewrite core logic
just because the strong models are busy.

## Decision
1. **Per-model fail-fast cooldowns in `proxy.py`.** On HTTP 429, fail-fast
   providers (`openrouter`, `groq`) record `model_cooldowns[model]` instead of a
   provider-wide deadline. Sibling models on the same provider still reach
   upstream; only the cooled model short-circuits. `/health` exposes per-model
   remaining cooldowns (`cooldown_remaining_sec` remains as the longest active).
2. **Finite proxy retries by default.** `.env.example` (and the reference local
   `.env`) ship `MAX_ATTEMPTS=10` instead of `0` (infinite). After the cap the
   proxy returns `503` (`proxy_max_attempts`) so the runner can rotate models
   instead of one request consuming the whole invocation timeout in-proxy.
   `MAX_ATTEMPTS=0` remains available for single-provider setups.
3. **Cooled-primary skip + wait-and-retry in `runner.py`.** A primary inside
   its cooldown is skipped like any other cooling candidate in `pick_models()`
   (healthy fallbacks run first; an all-cooled chain is empty). `runner.py`
   also merges active proxy `/health` model/key cooldowns into its state using
   a short cached fetch before selection. When every candidate for an
   invocation fails with a rate-limit error,
   `invoke_opencode()` sleeps until the earliest candidate cooldown expires
   (capped per wait by `rate_limit_wait_max_sec`, default 900s) and retries the
   chain, up to `rate_limit_retries` (default 3) rounds, before failing.
4. **Task tiers in the queue schema.** Tasks may carry
   `"tier": "architecture"` or `"small"` (aliases normalized in
   `normalize_task()`; unset = legacy standard/unrestricted chain).
   - `architecture` (architectural/refactoring/core-logic): coder and reviewer
     are restricted to `architecture_tier_models` (default: TokenRouter
     DeepSeek V4.1 Flash, Groq GPT-OSS-120B, OpenCode DeepSeek V4.1 Flash —
     the OpenCode leg is removable in config). If all allowlisted models are
     cooling down, the picked chain is empty: the invocation waits/retries
     per (3), and on exhaustion the cycle returns `retry_later` with the task
     left `pending`. Smaller models never execute architecture tasks.
   - `small` (boilerplate, tests, formatting, simple bug fixes): the normal
     chain, explicitly allowed to spill over to smaller models
     (e.g. Nemotron 3.5 Lightning, Flint Latest).
   `ao-orchestrator` classifies suggestions with this tier when planning via
   `./plan.sh` (`discover.py --enqueue`); `./preview.sh` shows `[tier:...]`.
5. **Bash entrypoints as the canonical operator surface.** `preview.sh`,
   `runner.sh`, `plan.sh` (enqueue-by-default wrapper over `discover.py`), and
   `logs.sh` (single-terminal tail of runner/proxy/watchdog) sit alongside
   `start.sh`/`stop.sh`/`status.sh`/`cleanup.sh`. Every script supports
   `-h`/`--help` describing its flags; Python wrappers append the underlying
   script's `--help` output.

## Consequences
- Short free-tier 429 windows (per-minute/per-hour limits) are ridden out
  automatically: rotation within a provider, demotion of cooled primaries, and
  bounded wait-and-retry keep a single task alive without manual restarts.
- Architecture-tier work trades throughput for quality: it can only progress on
  2–3 strong models, so it may pause for long stretches when they are exhausted
  (daily caps still surface as `retry_later`, never as weak-model rewrites).
- Per-model cooldowns assume limits are at least partly per-model. Account-level
  limits still walk the chain, but each step is now one fail-fast call plus the
  bounded runner waits, so this degrades gracefully rather than hanging.
- Tier correctness depends on tagging: `plan.sh` suggestions are classified by
  `ao-orchestrator` and should be skimmed in `preview.sh` before execution;
  untagged legacy tasks keep the unrestricted chain.
- OpenCode's SDK may still spend an invocation's timeout internally retrying a
  429-ing model before the runner rotates; the runner timeout remains the
  outer bound for that behavior.
