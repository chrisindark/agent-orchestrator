# Configuration Reference

Configuration is split across three files:
1. `.env` — proxy secrets and retry tuning (gitignored; copy from `.env.example`).
2. `projects.json` — models, timing, `queue_only` policy, and target repositories (gitignored; copy from `projects.example.json`).
3. `queues/<project>.json` — per-project FIFO task list (copy format from `queues/_template.json`).

---

## 1. Environment Variables (`.env` / Proxy & Runner)

| Variable | Component | Code Default | `.env.example` | Description |
| :--- | :--- | :--- | :--- | :--- |
| `TOKENROUTER_API_KEY` | `proxy.py` | *(optional if another key set)* | *(empty)* | Bearer token for TokenRouter. At least one provider key (`TOKENROUTER_API_KEY`, `OPENROUTER_API_KEY`, or `GROQ_API_KEY`) must be set at startup. |
| `<PREFIX>_API_KEY_2` / `_3` … (`TOKENROUTER_`, `OPENROUTER_`, `GROQ_`) | `proxy.py` | *(unset)* | *(not set)* | Extra account keys forming a **key pool** with the primary (`<PREFIX>_API_KEY`). Each key gets its own lock, per-provider adaptive spacing, and account-level 429 cooldown; the proxy round-robins requests and rotates to a healthy key after a 429. For fail-fast providers (OpenRouter/Groq) the proxy tries every currently-healthy pool key **within the same incoming request** before returning 429 to the runner. N keys allow up to N concurrent upstream calls (matching `max_parallel_repos`). Equivalent comma-separated form: `<PREFIX>_API_KEYS=key1,key2`; numbered keys need not be contiguous. |
| `PROXY_PORT` | `start.sh` / `status.sh` | `47821` | `47821` | Localhost port for `uvicorn proxy:app` and health checks. Read from the shell environment first, then `.env`, then defaults to `47821`. |
| `TOKENROUTER_UPSTREAM_BASE` | `proxy.py` | `https://api.tokenrouter.com/v1` | `https://api.tokenrouter.com/v1` | Upstream OpenAI-compatible base URL for TokenRouter (trailing slash stripped). |
| `OPENROUTER_API_KEY` | `proxy.py` | *(empty)* | *(empty)* | Optional OpenRouter API key exposed via `/providers/openrouter/v1/...`. |
| `OPENROUTER_UPSTREAM_BASE` | `proxy.py` | `https://openrouter.ai/api/v1` | `https://openrouter.ai/api/v1` | Upstream base URL for OpenRouter. |
| `GROQ_API_KEY` | `proxy.py` | *(empty)* | *(empty)* | Optional Groq API key exposed via `/providers/groq/v1/...`. |
| `GROQ_UPSTREAM_BASE` | `proxy.py` | `https://api.groq.com/openai/v1` | `https://api.groq.com/openai/v1` | Upstream base URL for Groq. |
| `PROVIDER_COOLDOWN_SEC` | `proxy.py` | `300.0` | `15.0` | Cooldown duration after HTTP `429` on fail-fast providers (`openrouter`, `groq`) when `Retry-After` is absent. Also applied to the rejected account key's cooldown; if another healthy pool key exists the request rotates to it instead of returning `429`. Once every configured account is exhausted, the cooldown is recorded **per model**: a `429` on one model does not block sibling models on the same provider, so the runner's fallback chain can rotate within a provider. `.env.example` tunes this down to `15.0`. |
| `TOKENROUTER_MIN_INTERVAL_SEC` / `OPENROUTER_MIN_INTERVAL_SEC` / `GROQ_MIN_INTERVAL_SEC` | `proxy.py` | inherits `MIN_INTERVAL_SEC` (`2.0`) | `15.0` / `3.0` / `2.0` | Optional per-provider base/floor spacing in seconds between consecutive requests on the same account key. Providers adapt independently, so TokenRouter throttling never slows OpenRouter/Groq. When unset, `MIN_INTERVAL_SEC` is the backward-compatible fallback. |
| `MIN_INTERVAL_SEC` | `proxy.py` | `2.0` | `15.0` | Legacy/global fallback minimum spacing in seconds between consecutive upstream requests for any provider without a `*_MIN_INTERVAL_SEC` override. Also serves as the adaptive floor when no provider override is set. |
| `ADAPTIVE_SUCCESS_STREAK` | `proxy.py` | `3` | `3` | Consecutive upstream successes for a provider before adaptive spacing relaxes multiplicatively toward its base/floor. A 429 resets the streak. |
| `ADAPTIVE_DECREASE_FACTOR` | `proxy.py` | `0.8` | `0.8` | Multiplicative relaxation factor applied to the provider's current spacing after `ADAPTIVE_SUCCESS_STREAK` successes (clamped to `0.0–1.0`), never below the provider's base floor. |
| `ADAPTIVE_INCREASE_STEP_SEC` | `proxy.py` | `2.0` | `2.0` | Additive spacing increase (seconds) applied to a provider on HTTP `429`; a larger numeric `Retry-After` raises it further, always capped by `ADAPTIVE_MAX_INTERVAL_SEC`. |
| `ADAPTIVE_MAX_INTERVAL_SEC` | `proxy.py` | `60.0` | `60.0` | Upper ceiling (seconds) for adaptive provider spacing. Clamped to at least the provider's base/floor. Setting the effective base spacing to `0` disables spacing (and adaptation) for that provider. |
| `MAX_WAIT_SEC` | `proxy.py` | `35.0` | `35.0` | Upper cap (seconds) on retry wait duration, including `Retry-After`. |
| `MAX_ATTEMPTS` | `proxy.py` | `0` | `10` | Max retries for transient errors on retry-enabled providers (`0` = retry indefinitely). When exceeded, returns HTTP `503` so `runner.py` fallbacks engage. A finite value (e.g. `10`, ~3 min of backoff) is recommended when fallbacks are configured. |
| `BACKOFF_BASE_SEC` | `proxy.py` | `2.0` | `2.0` | Base delay in seconds for exponential backoff (`base * 2^min(attempt, max_exp)`). |
| `BACKOFF_MAX_EXPONENT` | `proxy.py` | `4` | `4` | Maximum exponent applied to exponential backoff. |
| `JITTER_RATIO` | `proxy.py` | `0.3` | `0.3` | Symmetric random jitter ratio applied to backoff delays (clamped to `0.0–0.9`). |
| `ENFORCE_FREE_ONLY` | `proxy.py` | `1` | `1` | When truthy (`1`/`true`/`yes`), rejects models not ending in `-free` or `:free` on `tokenrouter`/`openrouter` with HTTP `403`. Groq free-tier models do not use a `-free` suffix, so Groq relies on the account's free-tier limit. |
| `REQUEST_TIMEOUT_SEC` | `proxy.py` | `300.0` | `300.0` | `httpx` request timeout in seconds (connect timeout is fixed at `30.0s`). |
| `OPENCODE_BIN` | `runner.py` | auto (`PATH`, else `~/.opencode/bin/opencode`) | *(not set)* | Override path to the OpenCode CLI executable. |
| `AO_NO_STDOUT_LOG` | `runner.py` / `start.sh` | *(unset)* | *(not set)* | When `1`, suppresses echoing `runner.log` lines to stdout (used by `start.sh` to avoid duplicating every line in `logs/watchdog.log`; errors/tracebacks still land there via stderr). |
| `AO_WATCHDOG_RETRY_BASE_SEC` | `start.sh` | `30` | *(not set)* | Base delay (seconds) before the watchdog restarts `runner.py` after an unexpected nonzero exit; doubles per consecutive failure. |
| `AO_WATCHDOG_RETRY_MAX_SEC` | `start.sh` | `300` | *(not set)* | Upper cap (seconds) on the watchdog's exponential restart backoff. |
| `AO_WATCHDOG_MAX_RETRIES` | `start.sh` | `5` | *(not set)* | Maximum consecutive retries after runner failures; once exceeded the watchdog gives up and exits instead of restarting forever. |
| `AO_WATCHDOG_HEALTHY_RUN_SEC` | `start.sh` | `300` | *(not set)* | If a runner run lasts at least this many seconds, the watchdog treats it as healthy and resets its consecutive-failure counter. |
| `AO_SKIP_GITLEAKS` | `git_push_staging.sh` | *(unset)* | *(not set)* | When `1`, skips the optional `gitleaks protect --staged --no-banner --redact` scan even if `gitleaks` is installed. The filename blocklist and built-in regex secret scan still run. |

> **Code defaults vs example tuning:** The "Code Default" column is what `proxy.py` uses when a variable is unset; `.env.example` is tuned example configuration, not a list of defaults. In particular `.env.example` sets `MIN_INTERVAL_SEC=15.0` (code `2.0`), `TOKENROUTER_MIN_INTERVAL_SEC=15.0` / `OPENROUTER_MIN_INTERVAL_SEC=3.0` / `GROQ_MIN_INTERVAL_SEC=2.0` (code: inherit `MIN_INTERVAL_SEC`), `MAX_ATTEMPTS=10` (code `0` = retry forever), and `PROVIDER_COOLDOWN_SEC=15.0` (code `300.0`). All other `.env.example` values match the code defaults shown above.

---

## 2. `projects.json` Schema

### Global fields

The "Default in code" column is what `runner.py` uses when a key is omitted. `projects.example.json` is example tuning and intentionally differs for a few keys (summarized after the table).

| Key | Type | Default in code | Purpose |
| :--- | :--- | :--- | :--- |
| `primary_model` | `string` | *(required)* | First model passed to `opencode run -m` (e.g., `tokenrouter-local/deepseek/deepseek-v4.1-flash-1214-free`). Used for any role without a role-specific model. |
| `fallback_models` | `string[]` | `[]` | Ordered fallback models tried if the active primary model fails. Models starting with `opencode/` are capped per day; any model hitting `429`/rate-limit cools down for `fallback_cooldown_sec`. Used for any role without a role-specific fallback list. To use the proxy's Groq/OpenRouter free tiers as fallbacks, define providers in OpenCode config (e.g. `groq-local` → `http://127.0.0.1:47821/providers/groq/v1`, `openrouter-local` → `http://127.0.0.1:47821/providers/openrouter/v1`, both `@opencode/ai/providers/openai-compatible` with `apiKey: "local-proxy"`) and list models such as `groq-local/openai/gpt-oss-120b` or `openrouter-local/openrouter/free`; proxy fail-fast 429 cooldowns (`PROVIDER_COOLDOWN_SEC`) then hand over to the next fallback. |
| `coder_model` | `string` | *(optional)* | Optional model override for `ao-coder`. Empty/unset falls back to `primary_model`. |
| `reviewer_model` | `string` | *(optional)* | Optional model override for `ao-reviewer`. Empty/unset falls back to `primary_model`. |
| `orchestrator_model` | `string` | *(optional)* | Optional model override for `ao-orchestrator` (including `discover.py` via `ask_orchestrator`). Empty/unset falls back to `primary_model`. |
| `coder_fallback_models` | `string[]` | *(optional)* | Optional fallback list for `ao-coder`. Empty/unset falls back to `fallback_models`. |
| `reviewer_fallback_models` | `string[]` | *(optional)* | Optional fallback list for `ao-reviewer`. Empty/unset falls back to `fallback_models`. |
| `orchestrator_fallback_models` | `string[]` | *(optional)* | Optional fallback list for `ao-orchestrator`. Empty/unset falls back to `fallback_models`. |
| `fallback_cooldown_sec` | `int` | `300` | Seconds to skip a model in `pick_models()` after a hard `429`/rate-limit failure. A cooled-down primary is skipped just like a cooling fallback; if no healthy candidate remains the chain is empty and `invoke_opencode()` waits for the earliest cooldown instead of calling a cooling model. |
| `quota_cooldown_sec` | `int` | `3600` | Seconds to mark a model quota-exhausted after an explicit `quota exceeded` error. Stored separately from `429` cooldowns (`model_quota_cooldowns`) so quota failures skip the model instead of entering a short rate-limit cooldown/wait loop. |
| `rate_limit_retries` | `int` | `3` | When every candidate model for an invocation fails with a rate-limit error, wait for the earliest cooldown to expire and retry the whole chain this many times before failing the invocation. `0` disables wait-and-retry. |
| `rate_limit_wait_max_sec` | `int` | `900` | Upper cap (seconds) on each rate-limit wait between retry rounds in `invoke_opencode()`. Raise it to ride out longer free-tier windows unattended. |
| `architecture_tier_models` | `string[]` | *(see defaults below)* | Allowlist of models permitted for queue tasks tagged `"tier": "architecture"` (architectural/refactoring/core-logic work). Coder and reviewer invocations for such tasks are restricted to these models (role order preserved, cooldowns/caps still honored); if all are cooling down, the invocation waits for the earliest cooldown (`rate_limit_*`) instead of spilling over to smaller models, and the task stays `pending` (`retry_later`) rather than being rewritten by a weaker model. Default when unset: `tokenrouter-local/deepseek/deepseek-v4.1-flash-1214-free`, `groq-local/openai/gpt-oss-120b`, `opencode/deepseek-v4.1-flash-free`. Override in `projects.json` to match your OpenCode provider names; remove the `opencode/*` entry if you do not want the daily-capped leg included. |
| `max_opencode_free_calls_per_day` | `int` | `30` | Daily limit on `opencode/*` fallback invocations tracked in `state/state.json`. |
| `max_review_rounds` | `int` | `3` | Max `ao-coder` → `test_cmd` → `ao-reviewer` rounds per task before stashing and marking `blocked`. |
| `git_guard_timeout_sec` | `int` | `600` | Timeout (seconds, clamped `>= 1`) for the `git_push_staging.sh` subprocess, including pre-commit hooks and builds it runs. Also overridable per project or per task (precedence: task > project > global). On timeout or `OSError` the task is marked `blocked` with `git_push_failed` metadata (`guard_failure: "timeout"` / `"os_error"`) instead of leaving state stuck. Retryable pre-commit hook failures (e.g., `ruff-format`, `prettier`, `eslint`, build errors) feed their ANSI-stripped, truncated output into `review_issues` and retry the coder loop while rounds remain; hard guard refusals (secrets/sensitive files, wrong branch, missing remote) block immediately. Commit-then-push/rebase failures keep the task `pending` with `push_pending` metadata and retry `--push-only` push without rerunning `ao-coder` (see `push_retry_max_attempts`, `push_retry_backoff_sec`). |
| `push_retry_max_attempts` | `int` | `3` | Maximum number of push/rebase attempts after a local commit exists (initial failure counts as attempt 1). When reached, the task blocks with `guard_failure: "push_retry_exhausted"` and commit/branch/attempt/error details. Resolved task > project > global. Minimum effective value is `1` (no automatic retry). |
| `push_retry_backoff_sec` | `int` | `30` | Base delay (seconds) before retrying a `push_pending` task; delay grows exponentially (`base * 2^(attempts-1)`) and is capped by `push_retry_max_backoff_sec`. `0` retries on the next cycle. Resolved task > project > global. |
| `push_retry_max_backoff_sec` | `int` | `900` | Upper cap (seconds) for exponential `push_pending` retry backoff. Clamped `>= push_retry_backoff_sec`. Resolved task > project > global. |
| `max_files_changed` | `int` | `0` | Optional diff-scope guardrail: maximum changed/untracked files allowed after the test gate passes, checked before `ao-reviewer`. `0` disables the check. |
| `max_lines_changed` | `int` | `0` | Optional diff-scope guardrail: maximum total changed lines (additions + deletions, including untracked file lines) allowed. `0` disables the check. |
| `allowed_paths` | `string[]` | `[]` | Optional diff-scope allowlist: changed/untracked paths must match at least one `fnmatch` glob or directory prefix ending with `/` (e.g., `src/`, `tests/`, `*.md`). Empty disables the check. |
| `forbidden_paths` | `string[]` | `[]` | Optional diff-scope denylist: changed/untracked paths matching any `fnmatch` glob or directory prefix ending with `/` are rejected. Empty disables the check. |
| `pause_between_tasks_sec` | `int` | `15` | Sleep duration (seconds, clamped `>= 1`) between active project cycles in continuous mode. Skipped for `idle`/`skip` outcomes. |
| `pause_when_idle_sec` | `int` | `300` | Maximum idle wait (seconds, clamped `>= 60`) when a full pass makes no progress and every outcome is `idle`/`skip`. With `watch_queues: true`, queue edits wake earlier (kqueue on macOS/BSD, ~1s poll fallback on Linux) and this acts as the fallback sweep interval (e.g., `900`–`1800`). Passes with `retry_later`/`error` outcomes use the short retry backoff instead. |
| `retry_backoff_sec` | `int` | `pause_between_tasks_sec` (`15`) | Wait (seconds, clamped `>= 1`) after a no-progress pass whose outcomes include `retry_later`/`error`. Capped by `retry_backoff_max_sec`; stop and queue-wake events still interrupt the wait. |
| `retry_backoff_max_sec` | `int` | `300` | Upper cap (seconds, clamped `>= 1`) for `retry_backoff_sec` after `retry_later`/`error` passes. |
| `idle_log_interval_sec` | `int` | `3600` | Minimum interval (seconds, clamped `>= 60`) between repeated idle/guard log lines. Guard reason details (e.g., changing disk %) are deduplicated by reason kind. |
| `idle_recheck_sec` | `int` | `0` | Only used when `queue_only: false`. `0` waits indefinitely after `idle_none` until `HEAD`/docs change; positive value re-checks after N seconds. |
| `watch_queues` | `bool` | `true` | Watch all resolved queue locations (`queues_dir`, per-project `tasks_file`, `<queues_dir>/<name>.json`, `<repo>/tasks.json`) and `state/` so queue edits or `stop.requested` wake the idle wait promptly. Uses stdlib `kqueue` on macOS/BSD and a 1s `Event.wait` poll fallback elsewhere. |
| `log_retention_days` | `int` | `14` | Days to retain per-step `logs/*.log` and `*.patch` files (`0` disables pruning). Pruned at startup and once every 24h while the loop runs. Core logs (`runner.log*`, `proxy.log*`, `watchdog.log*`) and their backups are preserved; all three core logs rotate at 5 MB × 3 backups (`runner.log` rename-rotated under `runner.log.lock`; externally held `proxy.log`/`watchdog.log` copy-truncated in place under `proxy.log.lock`/`watchdog.log.lock` so open append handles stay valid). |
| `min_free_disk_pct` | `float` | `15` | Pre-flight guard: pause execution passes when free disk space drops below this percentage on the orchestrator directory or any enabled project repo (`0` disables; unreadable paths are skipped). |
| `pause_on_battery` | `bool` | `false` | Pre-flight guard master switch: when `true`, pause execution passes while a laptop is running on battery below `pause_on_battery_pct` (macOS `pmset`; Linux sysfs `power_supply` including USB/Wireless online supplies). `false` disables the guard even if `pause_on_battery_pct` is set. |
| `pause_on_battery_pct` | `float` | `20` | Battery charge threshold (clamped `0`–`100`) used when `pause_on_battery` is `true`: execution pauses only while on battery and charge is strictly below this percentage, so a high-charge laptop keeps working. Charging or AC power never pauses. `0` (or a reported on-battery state with no readable percent) preserves legacy pause-on-any-battery behavior. If detection is unavailable (`None`), the guard never pauses. |
| `max_parallel_repos` | `int` | `1` | Max enabled repos processed concurrently. `1` (default) keeps the sequential loop; `N > 1` starts one strictly FIFO worker per enabled repo with up to `N` active repo cycles at once (clamped to enabled count); `0` means all enabled repos; negative values fall back to `1`. Overridden by `--max-parallel-repos`. Within any single repo, tasks always run one at a time in FIFO order. |
| `max_tasks_per_run` | `int` | `0` | Stop cleanly after processing this many tasks (`done`/`blocked`) in a single run (`0` = unlimited). Overridden by `--max-tasks`. Slots are reserved before dispatch so parallel repo workers cannot overshoot the limit; `idle`/`skip` cycles release their slot. Exits with status `10`; `start.sh`'s watchdog recognizes it and exits cleanly too. |
| `max_calls_per_day` | `int` | `0` | Pause execution passes once `daily_usage[today].total_calls` reaches this budget (`0` = unlimited). State is refreshed from disk before checks; checked between projects/tasks, so an in-flight task may finish slightly above the cap. |
| `queue_only` | `bool` | `true` | When `true`, empty queues go idle instead of invoking `ao-orchestrator`. Set `false` to re-enable automatic roadmap discovery. |
| `open_pr` | `bool` | `false` | Opt-in: after `git_push_staging.sh` succeeds on an eligible task branch (`target_branch != base_branch` and not in `PROTECTED_BRANCHES`), ensure a GitHub PR exists via `gh pr view` / `gh pr create` and record `pr_url` in completed/queue metadata. Skips cleanly with a warning if `gh` is missing or unauthenticated. |
| `wait_for_ci` | `bool` | `false` | Only used with `open_pr: true`. After PR creation, poll `gh pr checks --json` until checks settle or `ci_timeout_sec` elapses. Failed checks feed a truncated failure summary back into `review_issues` for the next coder round (up to `max_review_rounds`); `passed`/`unavailable` complete as done with `ci_status`, while `timeout` or exhausted rounds block with `pr_url` preserved. |
| `ci_timeout_sec` | `int` | `900` | Maximum seconds to wait for PR checks when `wait_for_ci` is enabled. |
| `ci_poll_sec` | `int` | `30` | Sleep interval in seconds between `gh pr checks` polls (clamped `>= 1` so `0` cannot busy-spin). Poll waits are stop-aware and end promptly on graceful stop (`ci_status: "stopped"`). |
| `opencode_standalone` | `bool` | `false` | When `false` (default), `opencode run` reuses the shared background OpenCode service (start it with `opencode service start`) to save RAM/swap. Set `true` to pass `--standalone` and skip the service dependency. |
| `opencode_timeout_sec` | `int` | `1800` | Global fallback per-invocation timeout (seconds) for `opencode run` when a role-specific timeout key is unset. Explicitly setting it overrides the per-role defaults below. |
| `coder_timeout_sec` | `int` | `opencode_timeout_sec` if set, else `900` | Per-invocation timeout (seconds, clamped `>= 1`) for `ao-coder`. Overrides `opencode_timeout_sec`; unset falls back to explicit `opencode_timeout_sec`, else `900` so a single coder model cannot stall for 30 minutes. |
| `reviewer_timeout_sec` | `int` | `opencode_timeout_sec` if set, else `300` | Per-invocation timeout (seconds, clamped `>= 1`) for `ao-reviewer`. Overrides `opencode_timeout_sec`; unset falls back to explicit `opencode_timeout_sec`, else `300`. |
| `orchestrator_timeout_sec` | `int` | `opencode_timeout_sec` if set, else `300` | Per-invocation timeout (seconds, clamped `>= 1`) for `ao-orchestrator` (including `ask_orchestrator`/`discover.py`). Overrides `opencode_timeout_sec`; unset falls back to explicit `opencode_timeout_sec`, else `300`. |
| `early_abort_rate_limit_hits` | `int` | `3` | Number of output lines showing rate-limit/fail-fast patterns (`429`, `rate limit`, `fail-fast`, `cooldown`, etc.) that abort the current `opencode run` early so the next fallback model starts promptly; `0` disables early abort. The aborted model is cooled down for `fallback_cooldown_sec` and a step log is still written. |
| `proxy_url` | `string` | `http://127.0.0.1:47821` | Proxy base URL used for the startup readiness check and cached cooldown-sync `/health` fetches by `runner.py` (also by `preview.py --discover` and `discover.py`). |
| `proxy_health_cache_sec` | `float` | `5.0` | Cache TTL (seconds) for the `GET /health` snapshot used by `sync_proxy_model_cooldowns()` before `pick_models()`. Parallel workers share one fetch per TTL so there is no per-call health latency; cached remaining cooldowns are aged by snapshot age so stale data never extends a deadline, and a fresh snapshot that no longer reports a previously proxy-sourced cooldown clears it. `0` disables caching (fresh fetch per invocation). |
| `proxy_health_timeout_sec` | `float` | `1.0` | Short timeout (seconds) for cooldown-sync `/health` fetches. Any timeout/connection/parse failure is treated as "proxy unavailable": the sync is a no-op, existing runner cooldowns remain intact, and task progress is never blocked or crashed. |
| `queues_dir` | `string` | `<repo>/queues` | Optional override directory for `<project>.json` queue files (`~` expanded). |
| `projects` | `object[]` | `[]` | List of managed repositories (schema below). |

> **Defaults vs `projects.example.json`:** `projects.example.json` tunes several keys away from the code defaults above: `fallback_cooldown_sec: 120` (default `300`), `rate_limit_retries: 2` (default `3`), `rate_limit_wait_max_sec: 300` (default `900`), `max_opencode_free_calls_per_day: 60` (default `30`), `pause_when_idle_sec: 900` (default `300`), and `max_calls_per_day: 300` (default `0` = unlimited). All other example values match the documented defaults; `git_guard_timeout_sec`, push-retry keys, per-role timeouts, and battery-guard keys are included so the documented schema is discoverable.

### Per-project fields (`projects[]`)

| Key | Type | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `name` | `string` | *(required)* | Unique project identifier; used for `queues/<name>.json`, `--project`, state keys, and log filenames. |
| `path` | `string` | *(required)* | Absolute path to the target git repository. |
| `branch` | `string` | `"staging"` | Expected checked-out branch. `runner.py` and `git_push_staging.sh` refuse any other branch. |
| `enabled` | `bool` | `false` | Whether the project is processed during default loop/preview runs. |
| `test_cmd` | `string` | `""` | Default deterministic shell gate executed after each coder round (600s timeout). Empty string skips the test gate. |
| `tasks_file` | `string` | *(optional)* | Explicit path to this project's queue JSON (`~` expanded). Precedence: `tasks_file` → `<queues_dir>/<name>.json` → `<repo>/tasks.json`. |
| `queue_only` | `bool` | *(inherits global)* | Optional per-project override of global `queue_only`. |
| `max_files_changed` | `int` | *(inherits global)* | Optional per-project override of global `max_files_changed`. |
| `max_lines_changed` | `int` | *(inherits global)* | Optional per-project override of global `max_lines_changed`. |
| `allowed_paths` | `string[]` | *(inherits global)* | Optional per-project override of global `allowed_paths`. |
| `forbidden_paths` | `string[]` | *(inherits global)* | Optional per-project override of global `forbidden_paths`. |
| `coder_model` / `reviewer_model` / `orchestrator_model` | `string` | *(inherits global role key, then `primary_model`)* | Optional per-project role model overrides. Precedence: per-project role key → global role key → `primary_model`. |
| `coder_timeout_sec` / `reviewer_timeout_sec` / `orchestrator_timeout_sec` | `int` | *(inherits global role timeout, then `opencode_timeout_sec`, then role default)* | Optional per-project role timeout overrides (clamped `>= 1`). Precedence: per-project role key → global role key → per-project `opencode_timeout_sec` → global `opencode_timeout_sec` → role default (`coder` `900`, `reviewer`/`orchestrator` `300`). |
| `coder_fallback_models` / `reviewer_fallback_models` / `orchestrator_fallback_models` | `string[]` | *(inherits global role key, then `fallback_models`)* | Optional per-project role fallback lists. Precedence: per-project role list → global role list → `fallback_models`. The `opencode/*` daily cap and `model_cooldowns` filtering apply identically across all roles. |
| `open_pr`, `wait_for_ci`, `ci_timeout_sec`, `ci_poll_sec` | `bool` / `int` | *(inherit global)* | Optional per-project overrides of the PR/CI feedback workflow. Task queue entries can override them again (precedence: task > project > global). |
| `git_guard_timeout_sec` | `int` | *(inherit global)* | Optional per-project override of the `git_push_staging.sh` subprocess timeout (default `600`s; task queue entries can override again). |
| `notes` | `string` | *(optional)* | Human-readable note (ignored by code). |

---

## 3. Queue File Format (`queues/<project>.json`)

Queue files may be either a top-level JSON array `[...]` or `{"tasks": [...]}`. Each entry can be either a plain string (shorthand title + instructions) or an object:

```json
[
  {
    "task_id": "example-fix-health-check",
    "title": "Add unit test for health endpoint timeout handling",
    "instructions": "Add a focused unit test verifying the health endpoint handles upstream timeouts cleanly without crashing.",
    "acceptance_criteria": [
      "Test covers timeout case",
      "Project lint and test suite pass"
    ],
    "files_to_check": [
      "tests/"
    ],
    "depends_on": [
      "example-add-health-endpoint"
    ],
    "test_cmd": "",
    "branch": "",
    "base_branch": "",
    "tier": "small",
    "max_files_changed": 0,
    "max_lines_changed": 0,
    "allowed_paths": [],
    "forbidden_paths": [],
    "status": "pending"
  }
]
```

- `task_id` is slugified (`[a-zA-Z0-9_-]`, lowercase, max 48 chars).
- Optional `depends_on` is a list of task IDs (each slugified and deduplicated) that must be `done` before this task can be popped. A dependency counts as satisfied when its ID appears in `state/state.json` `completed` or its queue entry has `"status": "done"`. Pending tasks with unmet dependencies are skipped (and `runner.py` logs a rate-limited waiting message); self-dependencies, missing dependency IDs, and dependencies on blocked tasks are treated as unmet without crashing. Queues without `depends_on` behave exactly as before.
- Optional `branch` targets a specific branch for this task (e.g., `feat/payments` or `test/self-suite`). Protected branches (`main`, `master`, `production`, `prod`) are refused as per-task overrides.
- Optional `tier` (`"architecture"` or `"small"`, aliases `arch`/`refactor`/`refactoring`/`complex`/`large` → architecture, `trivial`/`boilerplate`/`minor` → small; anything else/unset = standard unrestricted chain, preserving legacy queue behavior). `"architecture"` tasks (architectural/refactoring/core-logic) run coder+reviewer **only** on `architecture_tier_models` — smaller fallback models never rewrite them; when all allowlisted models are cooling down the invocation waits (`rate_limit_*` settings) and the task remains `pending` (`retry_later`) instead of failing over. `"small"` tasks (boilerplate, tests, formatting, simple bug fixes) use the normal chain and may spill over to smaller models such as `nemotron-3.5-lightning` / `flint-latest`. `plan.sh`/`discover.py` suggestions carry the tier chosen by `ao-orchestrator`; `preview.sh` shows it as `[tier:...]`.
- Optional task-level `open_pr` (default `false`), `wait_for_ci` (default `false`), `ci_timeout_sec` (default `900`), and `ci_poll_sec` (default `30`) override project/global PR + CI settings (precedence: task > project > global). `wait_for_ci` only takes effect when `open_pr` is enabled for an eligible non-protected task branch distinct from its `base_branch`. Optional task-level `git_guard_timeout_sec` overrides the project/global `git_push_staging.sh` subprocess timeout.
- Optional `base_branch` specifies where to branch from when `branch` does not yet exist locally or on `origin` (defaults to the project's configured `branch`, usually `staging`). After pushing or stashing on a task branch, `runner.py` switches cleanly back to the project's default branch.
- If `test_cmd` is empty or omitted, the project's default `test_cmd` is used.
- Optional diff-scope guardrails (`max_files_changed`, `max_lines_changed`, `allowed_paths`, `forbidden_paths`) may be set globally, per project, or per task. Task overrides project overrides global; unset or empty values disable the check. After the deterministic `test_cmd` gate passes and before `ao-reviewer` runs, violations are appended to the coder's review issues and the round continues so `ao-coder` can trim or fix scope (still bounded by `max_review_rounds`).
- `status` lifecycle: `pending` → `in_progress` → `done` or `blocked`. Every `blocked` path records consistent metadata (`last_error` and `issues`, plus branch/commit/guard details when applicable) in both `state.json` `projects.<name>.blocked` and the queue item, including `git_push_failed` guard failures. A `blocked` or `in_progress` task can be reset to `pending` with `python3 runner.py --project <name> --requeue <task_id>` (stores prior error under `previous_error` and removes the task from the project's state `blocked` list). Runner state saves merge `completed`/`blocked` three-way against `state/state.lock` so external requeues during an active cycle are preserved.
- Queue-versus-state drift is inspectable with `python3 runner.py --reconcile` (dry-run, no proxy/LLM) and repairable with `--reconcile --apply` (runner stopped; queue `pending` wins over state `blocked`, missing blocked entries are appended with `last_error`/`issues`, orphaned `in_progress` items reset based on state, and completed mismatches are synchronized). `preview.py` and `status.sh` display these conflicts explicitly.
- `discover.py --enqueue` also attaches `"source": "discovery"`, `"discovered_at"`, and `"rationale"` (when provided by `ao-orchestrator`).
- Items whose `task_id` already appears in `state/state.json` `completed` or `blocked` lists are skipped even if marked `pending`.

---

## 4. `GET /health` Response Fields

`proxy.py` exposes live metrics at `GET http://127.0.0.1:${PROXY_PORT}/health`:
- Config echoes: `ok`, `upstream`, `min_interval_sec` (legacy fallback, unchanged), `provider_min_interval_sec` (per-provider base/floor), `provider_current_interval_sec` (per-provider effective adaptive spacing), `adaptive_success_streak`, `adaptive_decrease_factor`, `adaptive_increase_step_sec`, `adaptive_max_interval_sec`, `max_wait_sec`, `max_attempts`, `backoff_base_sec`, `backoff_max_exponent`, `jitter_ratio`, `enforce_free_only`, `uptime_sec`.
- Counters: `total_requests`, `total_success`, `total_retries`, `consecutive_retries`, `total_retry_sleep_sec`, `in_flight`, `queued`.
- Last call info: `last_status`, `last_error`, `last_model`, `last_retry_wait_sec`.
- Token usage: `usage_requests`, `tokens_input`, `tokens_cache_read`, `tokens_output`, `tokens_reasoning`, `tokens_total`, `last_tokens`.
- Provider status: `provider_cooldown_sec` and `providers.{tokenrouter,openrouter,groq}` (`configured`, `key_count`, masked `keys[]` with per-key `in_flight`/`cooldown_remaining_sec`/counters, `upstream`, `fail_fast_429`, `min_interval_sec` (configured base/floor), `current_interval_sec` (effective adaptive spacing), `max_interval_sec` (ceiling), `consecutive_successes`, `cooldown_remaining_sec` (longest active), `model_cooldowns` (per-model remaining seconds, active only), `total_requests`, `total_success`, `total_429`).
- `runner.py` consumes `providers.*.model_cooldowns` (mapped from runner model ids such as `openrouter-local/<model>` to the proxy provider + raw model) and treats an all-keys-cooling provider (`keys[].cooldown_remaining_sec > 0` for every configured key) as a provider-wide cooldown for that provider's models, merging active deadlines into `state["model_cooldowns"]` before `pick_models()`.
