"""Local queueing & retry proxy for TokenRouter OpenAI-compatible API.

Features:
- Loads provider keys from env or orchestrator/.env (no hardcoded secrets)
- Multi-account key pool: TOKENROUTER_API_KEY(_2/_3 or _API_KEYS) gives each
  account its own asyncio.Lock, spacing, and 429 cooldown, so N accounts allow
  up to N concurrent upstream calls (one per rate-limit bucket); a single key
  preserves the original fully serialized behavior
- Per-provider adaptive minimum inter-request spacing: <PREFIX>_MIN_INTERVAL_SEC
  overrides MIN_INTERVAL_SEC (legacy fallback) per key; spacing relaxes after
  consecutive successes and tightens on 429/Retry-After (bounded floor/ceiling)
- Infinite (or capped) exponential backoff + jitter honoring Retry-After
- Fails fast on non-retryable client/auth errors (400, 401, 403, 404, 422)
- Optional ENFORCE_FREE_ONLY=1 guard refuses non-"-free" model IDs
- Timestamped retry and completion logs with token usage tracking (stream + non-stream)
- Exposes GET /health with live retry/queue/token metrics
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import json
import os
import pathlib
import random
import re
import time
from typing import Any

import httpx
from dotenv import load_dotenv
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

ROOT_DIR = pathlib.Path(__file__).resolve().parent
load_dotenv(pathlib.Path(__file__).resolve().parent / ".env")

TOKENROUTER_UPSTREAM_BASE = os.getenv("TOKENROUTER_UPSTREAM_BASE", "https://api.tokenrouter.com/v1").rstrip("/")
API_KEY = os.environ.get("TOKENROUTER_API_KEY", "").strip()
OPENROUTER_UPSTREAM_BASE = os.getenv("OPENROUTER_UPSTREAM_BASE", "https://openrouter.ai/api/v1").rstrip("/")
OPENROUTER_API_KEY = os.environ.get("OPENROUTER_API_KEY", "").strip()
GROQ_UPSTREAM_BASE = os.getenv("GROQ_UPSTREAM_BASE", "https://api.groq.com/openai/v1").rstrip("/")
GROQ_API_KEY = os.environ.get("GROQ_API_KEY", "").strip()

# Env prefix used for optional multi-account key pools. The primary key stays
# in <PREFIX>_API_KEY (and PROVIDERS[...]["api_key"]); extra accounts can be
# supplied as <PREFIX>_API_KEY_2, _3, ... or a comma-separated <PREFIX>_API_KEYS.
PROVIDER_ENV_PREFIX = {
    "tokenrouter": "TOKENROUTER",
    "openrouter": "OPENROUTER",
    "groq": "GROQ",
}


def _configured_keys(provider: str, pcfg: dict[str, Any]) -> list[str]:
    """Ordered, de-duplicated API keys for a provider (primary + pool extras)."""
    keys: list[str] = []
    primary = str(pcfg.get("api_key") or "").strip()
    if primary:
        keys.append(primary)
    prefix = PROVIDER_ENV_PREFIX.get(provider, provider.upper())
    for raw in os.getenv(f"{prefix}_API_KEYS", "").split(","):
        key = raw.strip()
        if key and key not in keys:
            keys.append(key)
    # Scan a small range so a gap (e.g. _2 unset but _3 set) does not hide keys.
    for idx in range(2, 21):
        extra = os.getenv(f"{prefix}_API_KEY_{idx}", "").strip()
        if extra and extra not in keys:
            keys.append(extra)
    return keys
def _parse_float_env(name: str) -> float | None:
    """Parse a non-negative float env var; empty/invalid values mean unset."""
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return None
    try:
        return max(0.0, float(raw))
    except ValueError:
        return None


PROVIDER_COOLDOWN_SEC = float(os.getenv("PROVIDER_COOLDOWN_SEC", "300.0"))
# Legacy/global fallback spacing. Per-provider <PREFIX>_MIN_INTERVAL_SEC values
# override it when set; the configured value is also the adaptive floor.
MIN_INTERVAL_SEC = float(os.getenv("MIN_INTERVAL_SEC", "2.0"))
PROVIDER_MIN_INTERVAL_SEC: dict[str, float | None] = {
    provider: _parse_float_env(f"{prefix}_MIN_INTERVAL_SEC")
    for provider, prefix in PROVIDER_ENV_PREFIX.items()
}
# Adaptive spacing (AIMD): relax after consecutive successes, tighten on 429.
ADAPTIVE_SUCCESS_STREAK = int(os.getenv("ADAPTIVE_SUCCESS_STREAK", "3"))
ADAPTIVE_DECREASE_FACTOR = float(os.getenv("ADAPTIVE_DECREASE_FACTOR", "0.8"))
ADAPTIVE_INCREASE_STEP_SEC = float(os.getenv("ADAPTIVE_INCREASE_STEP_SEC", "2.0"))
ADAPTIVE_MAX_INTERVAL_SEC = float(os.getenv("ADAPTIVE_MAX_INTERVAL_SEC", "60.0"))
MAX_WAIT_SEC = float(os.getenv("MAX_WAIT_SEC", "35.0"))
MAX_ATTEMPTS = int(os.getenv("MAX_ATTEMPTS", "0"))  # 0 = keep retrying transient errors
BACKOFF_BASE_SEC = float(os.getenv("BACKOFF_BASE_SEC", "2.0"))
BACKOFF_MAX_EXPONENT = int(os.getenv("BACKOFF_MAX_EXPONENT", "4"))
JITTER_RATIO = float(os.getenv("JITTER_RATIO", "0.3"))
ENFORCE_FREE_ONLY = os.getenv("ENFORCE_FREE_ONLY", "1").strip().lower() in {"1", "true", "yes"}
REQUEST_TIMEOUT_SEC = float(os.getenv("REQUEST_TIMEOUT_SEC", "300.0"))

PROVIDERS: dict[str, dict[str, Any]] = {
    "tokenrouter": {
        "upstream": TOKENROUTER_UPSTREAM_BASE,
        "api_key": API_KEY,
        "fail_fast_429": False,
        "require_free_suffix": True,
    },
    "openrouter": {
        "upstream": OPENROUTER_UPSTREAM_BASE,
        "api_key": OPENROUTER_API_KEY,
        "fail_fast_429": True,
        "require_free_suffix": True,
    },
    "groq": {
        "upstream": GROQ_UPSTREAM_BASE,
        "api_key": GROQ_API_KEY,
        "fail_fast_429": True,
        "require_free_suffix": False,
    },
}

if not any(_configured_keys(name, p) for name, p in PROVIDERS.items()):
    raise RuntimeError(
        "No provider API key is set. Add TOKENROUTER_API_KEY (or OPENROUTER_API_KEY / GROQ_API_KEY) to .env"
    )

provider_stats: dict[str, dict[str, Any]] = {
    name: {"total_requests": 0, "total_success": 0, "total_429": 0, "model_cooldowns": {}}
    for name in PROVIDERS
}

# Per-provider adaptive spacing state. ``current_interval_sec`` is None until
# adaptation moves away from the configured base/floor; spacing state is per
# provider so TokenRouter throttling never slows OpenRouter/Groq.
PROVIDER_ADAPTIVE_STATE: dict[str, dict[str, Any]] = {
    name: {"current_interval_sec": None, "consecutive_successes": 0}
    for name in PROVIDERS
}


def _interval_state(provider: str) -> dict[str, Any]:
    state = PROVIDER_ADAPTIVE_STATE.get(provider)
    if state is None:
        state = {"current_interval_sec": None, "consecutive_successes": 0}
        PROVIDER_ADAPTIVE_STATE[provider] = state
    return state


def provider_base_interval_sec(provider: str) -> float:
    """Configured base/floor spacing for a provider (override, else legacy)."""
    override = PROVIDER_MIN_INTERVAL_SEC.get(provider)
    base = override if override is not None else MIN_INTERVAL_SEC
    try:
        return max(0.0, float(base))
    except (TypeError, ValueError):
        return 0.0


def provider_max_interval_sec(provider: str) -> float:
    """Upper ceiling for adaptive spacing (never below the provider floor)."""
    base = provider_base_interval_sec(provider)
    try:
        ceiling = max(0.0, float(ADAPTIVE_MAX_INTERVAL_SEC))
    except (TypeError, ValueError):
        ceiling = base
    return max(base, ceiling)


def current_interval_sec(provider: str) -> float:
    """Effective spacing currently applied to this provider's requests."""
    base = provider_base_interval_sec(provider)
    if base <= 0.0:
        return 0.0
    ceiling = provider_max_interval_sec(provider)
    value = _interval_state(provider).get("current_interval_sec")
    if value is None:
        return base
    try:
        current = float(value)
    except (TypeError, ValueError):
        return base
    return max(base, min(ceiling, current))


def record_provider_success(provider: str) -> float:
    """Multiplicatively relax spacing after consecutive provider successes."""
    base = provider_base_interval_sec(provider)
    state = _interval_state(provider)
    if base <= 0.0:
        state["current_interval_sec"] = None
        state["consecutive_successes"] = 0
        return 0.0
    streak = int(state.get("consecutive_successes") or 0) + 1
    threshold = max(1, int(ADAPTIVE_SUCCESS_STREAK))
    current = current_interval_sec(provider)
    if streak >= threshold:
        streak = 0
        factor = max(0.0, min(1.0, float(ADAPTIVE_DECREASE_FACTOR)))
        current = max(base, current * factor)
        state["current_interval_sec"] = current
    state["consecutive_successes"] = streak
    return current


def record_provider_rate_limit(provider: str, retry_after: str | None = None) -> float:
    """Additively tighten spacing on 429 (honoring Retry-After), bounded."""
    base = provider_base_interval_sec(provider)
    state = _interval_state(provider)
    state["consecutive_successes"] = 0
    if base <= 0.0:
        state["current_interval_sec"] = None
        return 0.0
    ceiling = provider_max_interval_sec(provider)
    current = current_interval_sec(provider)
    step = max(0.0, float(ADAPTIVE_INCREASE_STEP_SEC))
    updated = min(ceiling, current + step)
    if retry_after:
        try:
            hint: float | None = max(1.0, float(retry_after))
        except ValueError:
            hint = None
        if hint is not None:
            updated = max(updated, min(ceiling, hint))
    updated = max(base, min(ceiling, updated))
    state["current_interval_sec"] = updated
    return updated

# Per-account key pool state: one asyncio.Lock + spacing/cooldown/counters per
# key. A single-key pool behaves exactly like the old global lock; a multi-key
# pool lets one request run per account concurrently (doubling free-tier buckets
# when multiple repo workers are active).
KEY_POOLS: dict[str, dict[str, dict[str, Any]]] = {}
_KEY_CURSORS: dict[str, int] = {}


def _mask_key(key: str) -> str:
    key = key.strip()
    if len(key) < 7:
        return "***"
    return f"{key[:3]}…{key[-4:]}"


def key_tag_for(provider: str, pcfg: dict[str, Any], key: str) -> str:
    """Stable per-account label for logs, e.g. key#1/2(tok…ab12)."""
    keys = _configured_keys(provider, pcfg)
    try:
        idx = keys.index(key) + 1
    except ValueError:
        idx = 0
    return f"key#{idx}/{len(keys)}({_mask_key(key)})"


# Coder prompts start "TASK ID: <slug>"; reviewer prompts start
# "Review changes for task <slug>". The id is slugified ASCII, so a raw-byte
# regex works on the JSON request body without fully decoding messages.
_TASK_ID_RE = re.compile(rb"(?:TASK ID:|Review changes for task)\s*([A-Za-z0-9][A-Za-z0-9_-]{0,47})")


def extract_task_id(body: bytes) -> str | None:
    if not body:
        return None
    match = _TASK_ID_RE.search(body)
    return match.group(1).decode("ascii", errors="ignore") if match else None


def _key_eligible_at(st: dict[str, Any], now: float) -> bool:
    try:
        return float(st.get("cooldown_until") or 0.0) <= now
    except (TypeError, ValueError):
        return True


async def acquire_key_state(provider: str, pcfg: dict[str, Any]) -> dict[str, Any] | None:
    """Pick the next usable account key for an attempt.

    Never returns a key whose ``cooldown_until`` is still in the future. A
    round-robin scan prefers an unlocked, non-cooling key; if only locked
    non-cooling keys remain, one is returned so the caller waits on its lock.
    When every key is cooling, fail-fast providers return ``None`` immediately
    (the caller emits the cooldown 429), while patient providers wait for the
    earliest cooldown only when it expires within ``MAX_WAIT_SEC`` and otherwise
    return ``None`` so the caller emits a deterministic cooldown/503 response.
    The returned state's lock serializes requests for that one account; different
    keys run concurrently.
    """
    keys = _configured_keys(provider, pcfg)
    if not keys:
        return None
    pool = KEY_POOLS.setdefault(provider, {})
    states: list[dict[str, Any]] = []
    for key in keys:
        st = pool.get(key)
        if st is None:
            st = {
                "key": key,
                "lock": asyncio.Lock(),
                "last_request_at": 0.0,
                "cooldown_until": 0.0,
                "requests": 0,
                "success": 0,
                "rate_limited": 0,
            }
            pool[key] = st
        states.append(st)

    n = len(states)

    def _pick(now: float) -> dict[str, Any] | None:
        # Prefer an unlocked, non-cooling key via round-robin.
        for _ in range(n):
            idx = _KEY_CURSORS.get(provider, 0) % n
            _KEY_CURSORS[provider] = (idx + 1) % n
            st = states[idx]
            if _key_eligible_at(st, now) and not st["lock"].locked():
                return st
        # All eligible keys are busy; return one so the caller waits on its
        # lock (never dispatch a cooling key).
        for _ in range(n):
            idx = _KEY_CURSORS.get(provider, 0) % n
            _KEY_CURSORS[provider] = (idx + 1) % n
            st = states[idx]
            if _key_eligible_at(st, now):
                return st
        return None

    now = time.monotonic()
    picked = _pick(now)
    if picked is not None:
        return picked

    # Every configured key is cooling down (single- and multi-key pools alike).
    earliest = min(states, key=lambda s: float(s.get("cooldown_until") or 0.0))
    try:
        remaining = float(earliest.get("cooldown_until") or 0.0) - now
    except (TypeError, ValueError):
        remaining = 0.0
    if remaining <= 0:
        return _pick(time.monotonic())
    if pcfg.get("fail_fast_429") or remaining > MAX_WAIT_SEC:
        return None

    # Patient provider: wait exactly until the earliest key is eligible again,
    # then clear its deadline so the selection below cannot return a cooling key
    # even if the wall clock did not visibly advance (e.g. mocked sleep).
    await asyncio.sleep(remaining)
    earliest["cooldown_until"] = 0.0
    picked = _pick(time.monotonic())
    return picked if picked is not None else earliest


def healthy_alternate_key(
    provider: str,
    current: dict[str, Any] | None,
    pcfg: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Another *currently configured* pool key that is not cooling down."""
    if current is None:
        return None
    allowed = set(_configured_keys(provider, pcfg)) if pcfg is not None else None
    now = time.monotonic()
    for key, st in KEY_POOLS.get(provider, {}).items():
        if st is current:
            continue
        if allowed is not None and key not in allowed:
            continue  # stale state for a key removed from configuration
        if st["cooldown_until"] <= now:
            return st
    return None


def pool_cooldown_remaining(provider: str, pcfg: dict[str, Any]) -> float:
    """Seconds until the earliest configured key leaves cooldown (0 if ready)."""
    pool = KEY_POOLS.get(provider, {})
    now = time.monotonic()
    remainings: list[float] = []
    for key in _configured_keys(provider, pcfg):
        st = pool.get(key)
        try:
            until = float(st.get("cooldown_until") or 0.0) if st else 0.0
        except (TypeError, ValueError):
            until = 0.0
        remainings.append(max(0.0, until - now))
    return min(remainings) if remainings else 0.0


def keypool_cooldown_response(
    provider: str,
    pcfg: dict[str, Any],
    pstats: dict[str, Any],
    model: str | None,
    remaining: float,
    task_ctx: str = "",
) -> JSONResponse:
    """Deterministic response when every pool key is still cooling down.

    Fail-fast providers (OpenRouter/Groq) keep their immediate 429 + per-model
    cooldown policy; patient providers return 503 so callers wait/fall back
    instead of sending a request guaranteed to hit 429.
    """
    cooldown = max(1.0, remaining)
    retry_s = max(1, int(round(cooldown)))
    fail_fast = bool(pcfg.get("fail_fast_429"))
    if fail_fast:
        pstats.setdefault("model_cooldowns", {})[model or ""] = time.monotonic() + cooldown
        status_code = 429
    else:
        status_code = 503
    stats["last_error"] = (
        f"{provider} key pool cooling down ({cooldown:.0f}s remaining)"
    )[:300]
    print(
        f"[proxy] {now_iso()} COOLDOWN {provider} {model or '-'} "
        f"{task_ctx}all configured account keys cooling; {cooldown:.0f}s remaining",
        flush=True,
    )
    return JSONResponse(
        status_code=status_code,
        headers={"Retry-After": str(retry_s)},
        content={
            "error": {
                "message": (
                    f"Provider '{provider}'"
                    + (f" model '{model}'" if model else "")
                    + f" has every configured account key in cooldown "
                    f"({cooldown:.0f}s remaining)."
                ),
                "type": "proxy_provider_cooldown",
            }
        },
    )


def fail_fast_429_response(
    provider: str,
    pcfg: dict[str, Any],
    pstats: dict[str, Any],
    model: str | None,
    ks: dict[str, Any] | None,
    retry_after: str | None,
    err_preview: str,
    task_ctx: str,
    key_tag: str,
) -> JSONResponse | None:
    """Handle a hard 429 for a fail-fast provider (OpenRouter/Groq).

    Records account-level cooldown on the rejected key. When another pool key
    is healthy, returns ``None`` so the shared retry loop rotates accounts;
    when every configured account is exhausted (or there is only one key),
    records the model cooldown and returns the immediate 429 response that
    tells the runner to fall back to another model/provider.
    """
    cooldown = parse_retry_after(retry_after, PROVIDER_COOLDOWN_SEC)
    until = time.monotonic() + cooldown
    if ks is not None:
        try:
            ks["cooldown_until"] = max(float(ks.get("cooldown_until") or 0.0), until)
        except (TypeError, ValueError):
            ks["cooldown_until"] = until

    if healthy_alternate_key(provider, ks, pcfg) is not None:
        stats["last_error"] = (
            f"{provider} HTTP 429 on {_mask_key(ks['key']) if ks else '?'} "
            "(alternate account key available; rotating)"
        )[:300]
        return None

    pstats.setdefault("model_cooldowns", {})[model or ""] = until
    stats["last_error"] = f"{provider} HTTP 429: {err_preview}"[:300]
    print(
        f"[proxy] {now_iso()} COOLDOWN {provider} {model or '-'} "
        f"{task_ctx}{key_tag} HTTP 429 on all account keys; cooling down {cooldown:.0f}s",
        flush=True,
    )
    return JSONResponse(
        status_code=429,
        headers={"Retry-After": str(int(round(cooldown)))},
        content={
            "error": {
                "message": (
                    f"Provider '{provider}' model '{model}' hit HTTP 429 on every configured "
                    f"account key; entering {cooldown:.0f}s cooldown. {err_preview}"
                ),
                "type": "proxy_provider_cooldown",
            }
        },
    )


def _model_cooldown_remaining(pstats: dict[str, Any], model: str | None) -> float:
    until = (pstats.get("model_cooldowns") or {}).get(model or "", 0.0)
    try:
        return max(0.0, float(until) - time.monotonic())
    except (TypeError, ValueError):
        return 0.0


def _provider_cooldown_remaining(pstats: dict[str, Any]) -> float:
    """Longest active per-model cooldown (back-compat summary for /health)."""
    now = time.monotonic()
    remaining = 0.0
    for until in (pstats.get("model_cooldowns") or {}).values():
        try:
            remaining = max(remaining, float(until) - now)
        except (TypeError, ValueError):
            continue
    return max(0.0, remaining)

app = FastAPI(title="TokenRouter Queue Proxy")
# Retained for test/back-compat; per-account spacing lives in KEY_POOLS[key].
last_request_at = 0.0
started_at = time.monotonic()
client = httpx.AsyncClient(timeout=httpx.Timeout(REQUEST_TIMEOUT_SEC, connect=30.0))

RETRYABLE_STATUS = {408, 429, 500, 502, 503, 504}
STRIP_RESPONSE_HEADERS = {
    "content-length",
    "transfer-encoding",
    "content-encoding",
    "connection",
    "keep-alive",
}

stats: dict[str, Any] = {
    "total_requests": 0,
    "total_success": 0,
    "total_retries": 0,
    "consecutive_retries": 0,
    "total_retry_sleep_sec": 0.0,
    "usage_requests": 0,
    "tokens_input": 0,
    "tokens_output": 0,
    "tokens_cache_read": 0,
    "tokens_reasoning": 0,
    "tokens_total": 0,
    "last_tokens": None,
    "last_status": None,
    "last_error": None,
    "last_model": None,
    "last_retry_wait_sec": 0.0,
    "in_flight": 0,
    "queued": 0,
}


class KeyLease:
    """Owning handle for an acquired per-account key lock.

    Pairs the serialization lock with the proxy-wide ``in_flight`` counter.
    Streaming responses own this lease for the full response lifecycle so the
    key stays reserved (and counted in-flight) until the stream finishes,
    errors, is aborted before its first chunk, or the client disconnects.
    ``release`` is idempotent for exactly-once cleanup.
    """

    def __init__(self, ks: dict[str, Any]) -> None:
        self.ks = ks
        self.released = False

    def release(self) -> None:
        if self.released:
            return
        self.released = True
        stats["in_flight"] -= 1
        self.ks["lock"].release()


class _FinalizeOnCloseStream:
    """Async iterator wrapper that runs a finalizer on exhaustion/close.

    Wraps the body generator so closing an unstarted iterator (or one retired
    before its first chunk) still triggers finalization, unlike a generator's
    own ``finally`` which only runs once its body has been entered.
    """

    def __init__(self, inner: Any, finalize: Any) -> None:
        self._inner = inner
        self._finalize = finalize

    def __aiter__(self) -> "_FinalizeOnCloseStream":
        return self

    async def __anext__(self) -> Any:
        try:
            return await self._inner.__anext__()
        except StopAsyncIteration:
            await self._finalize()
            raise
        except BaseException:
            with contextlib.suppress(Exception):
                await self._finalize()
            raise

    async def aclose(self) -> None:
        try:
            aclose = getattr(self._inner, "aclose", None)
            if aclose is not None:
                await aclose()
        finally:
            await self._finalize()


class LeasedStreamingResponse(StreamingResponse):
    """StreamingResponse that owns a key lease for the full body lifecycle.

    Guarantees the lease, upstream connection close, and usage accounting are
    finalized exactly once whether the stream completes, fails upstream, is
    cancelled mid-body, aborts before headers/first chunk, or is closed while
    unstarted. That makes the response wrapper, not the body generator, the
    single owner of cleanup.
    """

    def __init__(
        self,
        content: Any,
        *,
        lease: KeyLease,
        on_finalize: Any,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        media_type: str | None = None,
    ) -> None:
        self._lease = lease
        self._on_finalize = on_finalize
        self._finalized = False
        self._stream = _FinalizeOnCloseStream(content, self.finalize)
        super().__init__(
            self._stream,
            status_code=status_code,
            headers=headers,
            media_type=media_type,
        )

    async def finalize(self) -> None:
        if self._finalized:
            return
        self._finalized = True
        try:
            await self._on_finalize()
        finally:
            self._lease.release()

    async def aclose(self) -> None:
        await self._stream.aclose()

    async def __call__(self, scope: Any, receive: Any, send: Any) -> None:
        try:
            await super().__call__(scope, receive, send)
        finally:
            await self.aclose()


def now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).astimezone().isoformat(timespec="seconds")


def parse_retry_after(retry_after: str | None, fallback: float) -> float:
    if retry_after:
        try:
            return max(1.0, float(retry_after))
        except ValueError:
            pass
    return max(1.0, fallback)


def compute_wait(attempt: int, retry_after: str | None) -> float:
    if retry_after:
        try:
            return max(1.0, min(float(retry_after), MAX_WAIT_SEC))
        except ValueError:
            pass
    base = min(BACKOFF_BASE_SEC * (2 ** min(attempt, BACKOFF_MAX_EXPONENT)), MAX_WAIT_SEC)
    jitter = max(0.0, min(JITTER_RATIO, 0.9))
    return max(0.5, min(base * random.uniform(1.0 - jitter, 1.0 + jitter), MAX_WAIT_SEC))


def extract_usage(payload: Any) -> tuple[dict[str, int] | None, list[str]]:
    if not isinstance(payload, dict):
        return None, []
    usage = payload.get("usage")
    if not isinstance(usage, dict):
        return None, []
    raw_keys = sorted(usage.keys())
    p_details = usage.get("prompt_tokens_details") if isinstance(usage.get("prompt_tokens_details"), dict) else {}
    c_details = usage.get("completion_tokens_details") if isinstance(usage.get("completion_tokens_details"), dict) else {}
    prompt_total = int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0)
    completion = int(usage.get("completion_tokens") or usage.get("output_tokens") or 0)
    cache_read = int(
        p_details.get("cached_tokens")
        or usage.get("prompt_cache_hit_tokens")
        or usage.get("cache_read_input_tokens")
        or 0
    )
    if "prompt_cache_miss_tokens" in usage and usage.get("prompt_cache_miss_tokens") is not None:
        uncached_input = int(usage.get("prompt_cache_miss_tokens") or 0)
    elif cache_read > 0 and prompt_total >= cache_read:
        # OpenAI/DeepSeek report prompt_tokens INCLUDING cached tokens; keep them disjoint
        uncached_input = prompt_total - cache_read
    else:
        uncached_input = prompt_total
    reasoning = int(c_details.get("reasoning_tokens") or 0)
    total = int(usage.get("total_tokens") or (uncached_input + cache_read + completion))
    return (
        {
            "input": uncached_input,
            "cache_read": cache_read,
            "output": completion,
            "reasoning": reasoning,
            "total": total,
        },
        raw_keys,
    )


_logged_usage_keys = False
_seen_tool_sets: set[tuple[str, ...]] = set()


def record_usage(
    model: str | None,
    path: str,
    status_code: int,
    is_stream: bool,
    elapsed_sec: float,
    usage: dict[str, int] | None,
    raw_keys: list[str] | None = None,
    key_tag: str = "",
    task_id: str | None = None,
) -> None:
    global _logged_usage_keys
    if usage:
        if raw_keys and not _logged_usage_keys:
            _logged_usage_keys = True
            print(f"[proxy] {now_iso()} USAGE_KEYS {raw_keys}", flush=True)
        stats["usage_requests"] += 1
        stats["tokens_input"] += usage["input"]
        stats["tokens_cache_read"] += usage["cache_read"]
        stats["tokens_output"] += usage["output"]
        stats["tokens_reasoning"] += usage["reasoning"]
        stats["tokens_total"] += usage["total"]
        stats["last_tokens"] = usage
        usage_note = (
            f"in={usage['input']} cache={usage['cache_read']} "
            f"out={usage['output']} reas={usage['reasoning']} total={usage['total']}"
        )
    else:
        usage_note = "usage=none"
    ctx = f"task={task_id} " if task_id else ""
    key_ctx = f"{key_tag} " if key_tag else ""
    print(
        f"[proxy] {now_iso()} OK {model or '-'} /{path} status={status_code} "
        f"stream={is_stream} dur={elapsed_sec:.1f}s {ctx}{key_ctx}{usage_note}",
        flush=True,
    )


def parse_request_meta(body: bytes) -> tuple[bool, str | None, tuple[str, ...]]:
    if not body:
        return False, None, ()
    try:
        payload = json.loads(body)
        if isinstance(payload, dict):
            tools_raw = payload.get("tools") or []
            tool_names: list[str] = []
            if isinstance(tools_raw, list):
                for item in tools_raw:
                    if isinstance(item, dict):
                        fn = item.get("function")
                        name = fn.get("name") if isinstance(fn, dict) else item.get("name")
                        if name:
                            tool_names.append(str(name))
            raw_model = payload.get("model")
            model = raw_model if isinstance(raw_model, str) else None
            return bool(payload.get("stream", False)), model, tuple(sorted(set(tool_names)))
    except Exception:
        pass
    return False, None, ()


def clean_headers(headers: httpx.Headers) -> dict[str, str]:
    return {k: v for k, v in headers.items() if k.lower() not in STRIP_RESPONSE_HEADERS}


@app.get("/health")
async def health():
    now_mono = time.monotonic()
    providers_health = {}
    for name, pcfg in PROVIDERS.items():
        pstats = provider_stats[name]
        model_cooldowns = {
            model: round(float(until) - now_mono, 1)
            for model, until in (pstats.get("model_cooldowns") or {}).items()
            if float(until) > now_mono
        }
        key_states = KEY_POOLS.get(name, {})
        keys_health = []
        for key in _configured_keys(name, pcfg):
            st = key_states.get(key)
            keys_health.append(
                {
                    "key": _mask_key(key),
                    "in_flight": bool(st and st["lock"].locked()),
                    "cooldown_remaining_sec": round(
                        max(0.0, (st["cooldown_until"] if st else 0.0) - now_mono), 1
                    ),
                    "total_requests": st["requests"] if st else 0,
                    "total_success": st["success"] if st else 0,
                    "total_429": st["rate_limited"] if st else 0,
                }
            )
        providers_health[name] = {
            "configured": bool(_configured_keys(name, pcfg)),
            "key_count": len(keys_health),
            "keys": keys_health,
            "upstream": pcfg["upstream"],
            "fail_fast_429": pcfg["fail_fast_429"],
            "min_interval_sec": round(provider_base_interval_sec(name), 3),
            "current_interval_sec": round(current_interval_sec(name), 3),
            "max_interval_sec": round(provider_max_interval_sec(name), 3),
            "consecutive_successes": int(
                _interval_state(name).get("consecutive_successes") or 0
            ),
            "cooldown_remaining_sec": round(_provider_cooldown_remaining(pstats), 1),
            "model_cooldowns": model_cooldowns,
            "total_requests": pstats["total_requests"],
            "total_success": pstats["total_success"],
            "total_429": pstats["total_429"],
        }
    return JSONResponse(
        {
            "ok": True,
            "upstream": TOKENROUTER_UPSTREAM_BASE,
            "min_interval_sec": MIN_INTERVAL_SEC,
            "provider_min_interval_sec": {
                name: round(provider_base_interval_sec(name), 3) for name in PROVIDERS
            },
            "provider_current_interval_sec": {
                name: round(current_interval_sec(name), 3) for name in PROVIDERS
            },
            "adaptive_success_streak": ADAPTIVE_SUCCESS_STREAK,
            "adaptive_decrease_factor": ADAPTIVE_DECREASE_FACTOR,
            "adaptive_increase_step_sec": ADAPTIVE_INCREASE_STEP_SEC,
            "adaptive_max_interval_sec": ADAPTIVE_MAX_INTERVAL_SEC,
            "max_wait_sec": MAX_WAIT_SEC,
            "max_attempts": MAX_ATTEMPTS,
            "backoff_base_sec": BACKOFF_BASE_SEC,
            "backoff_max_exponent": BACKOFF_MAX_EXPONENT,
            "jitter_ratio": JITTER_RATIO,
            "enforce_free_only": ENFORCE_FREE_ONLY,
            "provider_cooldown_sec": PROVIDER_COOLDOWN_SEC,
            "uptime_sec": round(now_mono - started_at, 1),
            "providers": providers_health,
            **stats,
        }
    )


async def _forward_to_provider(provider: str, path: str, request: Request):
    pcfg = PROVIDERS.get(provider)
    if not pcfg:
        return JSONResponse(
            status_code=404,
            content={"error": {"message": f"Unknown provider '{provider}'", "type": "unknown_provider"}},
        )
    if not _configured_keys(provider, pcfg):
        return JSONResponse(
            status_code=503,
            content={
                "error": {
                    "message": f"Provider '{provider}' is not configured (missing API key in .env).",
                    "type": "provider_unconfigured",
                }
            },
        )

    pstats = provider_stats[provider]

    body = await request.body()
    is_stream, model, tool_names = parse_request_meta(body)
    task_id = extract_task_id(body)
    if tool_names and tool_names not in _seen_tool_sets:
        _seen_tool_sets.add(tool_names)
        print(
            f"[proxy] {now_iso()} TOOLS ({len(tool_names)}) {provider}:{model or '-'}: {','.join(tool_names)}",
            flush=True,
        )

    # Guard against accidentally routing to paid models (TokenRouter uses '-free', OpenRouter uses ':free')
    if ENFORCE_FREE_ONLY and pcfg["require_free_suffix"] and model and not model.endswith(("-free", ":free")):
        return JSONResponse(
            status_code=403,
            content={
                "error": {
                    "message": f"ENFORCE_FREE_ONLY=1 blocked non-free model '{model}' on {provider}. Use '-free' / ':free' or disable guard.",
                    "type": "free_only_guard",
                }
            },
        )

    # Per-model fail-fast cooldown: a 429 on one model must not block sibling
    # models on the same provider (e.g. other OpenRouter free models).
    if pcfg["fail_fast_429"] and model:
        rem = _model_cooldown_remaining(pstats, model)
        if rem > 0:
            rem_s = int(round(rem))
            return JSONResponse(
                status_code=429,
                headers={"Retry-After": str(max(1, rem_s))},
                content={
                    "error": {
                        "message": f"Provider '{provider}' model '{model}' is in hard-429 cooldown ({rem_s}s remaining).",
                        "type": "proxy_provider_cooldown",
                    }
                },
            )

    headers = {
        "Content-Type": request.headers.get("content-type", "application/json"),
        "Accept": request.headers.get("accept", "*/*"),
    }
    url = f"{pcfg['upstream']}/{path}"

    stats["total_requests"] += 1
    pstats["total_requests"] += 1
    stats["last_model"] = f"{provider}:{model}" if (provider != "tokenrouter" and model) else (model or stats["last_model"])
    req_started = time.monotonic()
    attempt = 0
    ks: dict[str, Any] | None = None
    attempt_had_429 = False

    while True:
        attempt_had_429 = False
        ks = await acquire_key_state(provider, pcfg)
        if ks is None:
            if not _configured_keys(provider, pcfg):
                return JSONResponse(
                    status_code=503,
                    content={
                        "error": {
                            "message": f"Provider '{provider}' has no usable API key.",
                            "type": "provider_unconfigured",
                        }
                    },
                )
            # Every configured key is cooling down; never dispatch to one.
            task_ctx = f"task={task_id} " if task_id else ""
            return keypool_cooldown_response(
                provider,
                pcfg,
                pstats,
                model,
                pool_cooldown_remaining(provider, pcfg),
                task_ctx,
            )
        key_tag = key_tag_for(provider, pcfg, ks["key"])
        task_ctx = f"task={task_id} " if task_id else ""
        stats["queued"] += 1
        dequeued = False
        lease_handed_off = False
        try:
            await ks["lock"].acquire()
            lease = KeyLease(ks)
            try:
                stats["queued"] -= 1
                dequeued = True
                stats["in_flight"] += 1
                ks["requests"] += 1
                headers["Authorization"] = f"Bearer {ks['key']}"
                interval = current_interval_sec(provider)
                elapsed = time.monotonic() - ks["last_request_at"]
                if elapsed < interval:
                    await asyncio.sleep(interval - elapsed)
                ks["last_request_at"] = time.monotonic()
                print(
                    f"[proxy] {now_iso()} REQUEST {provider} {model or '-'} "
                    f"{task_ctx}{key_tag} stream={is_stream} attempt={attempt + 1}",
                    flush=True,
                )

                if is_stream:
                    req = client.build_request(
                        request.method, url, headers=headers, content=body
                    )
                    resp = await client.send(req, stream=True)
                    stats["last_status"] = resp.status_code

                    if resp.status_code not in RETRYABLE_STATUS:
                        if 200 <= resp.status_code < 300:
                            stats["total_success"] += 1
                            pstats["total_success"] += 1
                            ks["success"] += 1
                            stats["consecutive_retries"] = 0
                            stats["last_error"] = None
                            record_provider_success(provider)
                        else:
                            err_body = await resp.aread()
                            stats["last_error"] = err_body[:300].decode("utf-8", errors="replace")
                            resp_headers = clean_headers(resp.headers)
                            media = resp.headers.get("content-type", "application/json")
                            status_code = resp.status_code
                            await resp.aclose()
                            return Response(content=err_body, status_code=status_code, headers=resp_headers, media_type=media)

                        resp_headers = clean_headers(resp.headers)
                        media = resp.headers.get("content-type", "text/event-stream")
                        status_code = resp.status_code
                        stream_state: dict[str, Any] = {"usage": None, "usage_keys": None}

                        async def gen():
                            pending = b""
                            async for chunk in resp.aiter_bytes():
                                if chunk:
                                    pending += chunk
                                    while b"\n" in pending:
                                        line, pending = pending.split(b"\n", 1)
                                        line = line.strip()
                                        if line.startswith(b"data:") and b'"usage"' in line:
                                            raw = line[5:].strip()
                                            if raw and raw != b"[DONE]":
                                                try:
                                                    parsed, keys = extract_usage(json.loads(raw))
                                                    if parsed:
                                                        stream_state["usage"] = parsed
                                                        stream_state["usage_keys"] = keys
                                                except Exception:
                                                    pass
                                yield chunk
                            if pending.strip().startswith(b"data:") and b'"usage"' in pending:
                                raw = pending.strip()[5:].strip()
                                if raw and raw != b"[DONE]":
                                    try:
                                        parsed, keys = extract_usage(json.loads(raw))
                                        if parsed:
                                            stream_state["usage"] = parsed
                                            stream_state["usage_keys"] = keys
                                    except Exception:
                                        pass

                        async def finalize_stream() -> None:
                            try:
                                await resp.aclose()
                            finally:
                                record_usage(
                                    model,
                                    f"{provider}/{path}" if provider != "tokenrouter" else path,
                                    status_code,
                                    True,
                                    time.monotonic() - req_started,
                                    stream_state["usage"],
                                    stream_state["usage_keys"],
                                    key_tag=key_tag,
                                    task_id=task_id,
                                )

                        response = LeasedStreamingResponse(
                            gen(),
                            lease=lease,
                            on_finalize=finalize_stream,
                            status_code=status_code,
                            headers=resp_headers,
                            media_type=media,
                        )
                        lease_handed_off = True
                        return response

                    err_bytes = await resp.aread()
                    err_preview = err_bytes[:300].decode("utf-8", errors="replace")
                    retry_after = resp.headers.get("retry-after")
                    status_code = resp.status_code
                    await resp.aclose()
                    if status_code == 429:
                        pstats["total_429"] += 1
                        attempt_had_429 = True
                        ks["rate_limited"] += 1
                        record_provider_rate_limit(provider, retry_after)
                        if pcfg["fail_fast_429"]:
                            exhausted = fail_fast_429_response(
                                provider,
                                pcfg,
                                pstats,
                                model,
                                ks,
                                retry_after,
                                err_preview,
                                task_ctx,
                                key_tag,
                            )
                            if exhausted is not None:
                                return exhausted
                    wait = compute_wait(attempt, retry_after)
                    status_note = f"HTTP {status_code}: {err_preview}"
                else:
                    resp = await client.request(
                        request.method, url, headers=headers, content=body
                    )
                    stats["last_status"] = resp.status_code

                    if resp.status_code not in RETRYABLE_STATUS:
                        if 200 <= resp.status_code < 300:
                            stats["total_success"] += 1
                            pstats["total_success"] += 1
                            ks["success"] += 1
                            stats["consecutive_retries"] = 0
                            stats["last_error"] = None
                            record_provider_success(provider)
                            parsed_usage: dict[str, int] | None = None
                            parsed_keys: list[str] | None = None
                            if "json" in resp.headers.get("content-type", "").lower():
                                try:
                                    parsed_usage, parsed_keys = extract_usage(resp.json())
                                except Exception:
                                    parsed_usage, parsed_keys = None, None
                            record_usage(
                                model,
                                f"{provider}/{path}" if provider != "tokenrouter" else path,
                                resp.status_code,
                                False,
                                time.monotonic() - req_started,
                                parsed_usage,
                                parsed_keys,
                                key_tag=key_tag,
                                task_id=task_id,
                            )
                        else:
                            stats["last_error"] = resp.content[:300].decode("utf-8", errors="replace")
                        return Response(
                            content=resp.content,
                            status_code=resp.status_code,
                            headers=clean_headers(resp.headers),
                            media_type=resp.headers.get("content-type"),
                        )

                    err_preview = resp.content[:300].decode("utf-8", errors="replace")
                    retry_after = resp.headers.get("retry-after")
                    if resp.status_code == 429:
                        pstats["total_429"] += 1
                        attempt_had_429 = True
                        ks["rate_limited"] += 1
                        record_provider_rate_limit(provider, retry_after)
                        if pcfg["fail_fast_429"]:
                            exhausted = fail_fast_429_response(
                                provider,
                                pcfg,
                                pstats,
                                model,
                                ks,
                                retry_after,
                                err_preview,
                                task_ctx,
                                key_tag,
                            )
                            if exhausted is not None:
                                return exhausted
                    wait = compute_wait(attempt, retry_after)
                    status_note = f"HTTP {resp.status_code}: {err_preview}"
            finally:
                if not lease_handed_off:
                    lease.release()
        except httpx.HTTPError as exc:
            wait = compute_wait(attempt, None)
            status_note = f"{type(exc).__name__}: {exc}"
        finally:
            if not dequeued:
                stats["queued"] = max(0, stats["queued"] - 1)

        attempt += 1
        stats["total_retries"] += 1
        stats["consecutive_retries"] += 1
        stats["total_retry_sleep_sec"] = round(stats["total_retry_sleep_sec"] + wait, 1)
        stats["last_error"] = status_note[:300]
        stats["last_retry_wait_sec"] = round(wait, 1)

        # Record account-level key cooldown for any 429 before a possible
        # MAX_ATTEMPTS 503 return so the next request does not dispatch to the
        # rejected key. The fail-fast path already set a (longer) deadline via
        # fail_fast_429_response; keep the max.
        if attempt_had_429 and ks is not None:
            try:
                existing = float(ks.get("cooldown_until") or 0.0)
            except (TypeError, ValueError):
                existing = 0.0
            ks["cooldown_until"] = max(existing, time.monotonic() + wait)

        if MAX_ATTEMPTS and attempt >= MAX_ATTEMPTS:
            return JSONResponse(
                status_code=503,
                content={
                    "error": {
                        "message": f"Proxy gave up after {attempt} attempts: {status_note}",
                        "type": "proxy_max_attempts",
                    }
                },
            )

        # If another pool key is healthy, rotate to it almost immediately
        # instead of sleeping the full same-account backoff.
        alternate = healthy_alternate_key(provider, ks, pcfg) if attempt_had_429 else None
        if alternate is not None:
            sleep_for = min(wait, 0.5)
            print(
                f"[proxy] {now_iso()} KEY-FAILOVER {provider} {task_ctx}"
                f"{key_tag_for(provider, pcfg, ks['key']) if ks else '?'} -> "
                f"{key_tag_for(provider, pcfg, alternate['key'])} after 429; "
                "retrying on alternate account",
                flush=True,
            )
        else:
            sleep_for = wait

        print(
            f"[proxy] {now_iso()} RETRY {provider} {model or '-'} {task_ctx}{key_tag} "
            f"{status_note[:180]} on /{path}; retry #{attempt} in {sleep_for:.1f}s",
            flush=True,
        )
        await asyncio.sleep(sleep_for)


@app.api_route("/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def forward(path: str, request: Request):
    return await _forward_to_provider("tokenrouter", path, request)


@app.api_route("/providers/{provider}/v1/{path:path}", methods=["GET", "POST", "PUT", "DELETE"])
async def forward_provider(provider: str, path: str, request: Request):
    return await _forward_to_provider(provider.lower(), path, request)
