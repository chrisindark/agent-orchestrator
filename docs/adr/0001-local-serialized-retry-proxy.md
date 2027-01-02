# ADR 0001: Local Serialized Queue & Retry Proxy

## Status
Accepted (2026-12-31). Amended by ADR 0004 (per-model fail-fast cooldowns, finite retry default) and ADR 0005 (per-account key pools replace the single global lock; per-provider adaptive spacing added in the proxy internals).

## Context
Automated multi-step agent loops (`orchestrator` → `coder` → `reviewer`) generate bursts of OpenAI-compatible chat-completion requests against rate-limited upstream free-tier endpoints (e.g., TokenRouter). Without centralization:
- Concurrent or back-to-back calls trigger HTTP `429` bursts and abort long-running tasks mid-flight.
- Each tool or agent would have to re-implement backoff, jitter, and `Retry-After` handling.
- A misconfigured model ID could accidentally route automated loops to a paid model.

## Decision
1. **Run a single local FastAPI proxy (`proxy.py`)** on `http://127.0.0.1:47821/v1` that loads `TOKENROUTER_API_KEY` from `.env` (or the process environment).
2. **Serialize upstream requests** with a global `asyncio.Lock` and enforce a minimum spacing interval (`MIN_INTERVAL_SEC`, default `2.0s`).
3. **Retry transient failures patiently** (`408`, `429`, `500`, `502`, `503`, `504`, and `httpx.HTTPError`) using exponential backoff with jitter (`BACKOFF_BASE_SEC`, `BACKOFF_MAX_EXPONENT`, `JITTER_RATIO`, capped at `MAX_WAIT_SEC`), honoring `Retry-After`. Default `MAX_ATTEMPTS=0` waits indefinitely rather than dropping tasks.
4. **Fail fast on non-retryable client/auth errors** (`400`, `401`, `403`, `404`, `422`).
5. **Enforce a free-only guard by default** (`ENFORCE_FREE_ONLY=1`), rejecting any request whose `model` does not end in `-free` with HTTP `403`.
6. **Expose live metrics at `GET /health`** covering retry counts, queue/in-flight counts, and accumulated token usage across both streaming SSE and non-streaming JSON responses.

## Consequences
- Transient rate limits slow the loop down instead of killing active tasks.
- API keys remain in `.env` and never need to be duplicated into each OpenCode invocation or target repository.
- Throughput is intentionally capped to one upstream request in flight at a time.
- The free-only guard relies on model ID naming (`*-free`); upstream providers that rename paid/free models require updating the guard or setting `ENFORCE_FREE_ONLY=0`.
