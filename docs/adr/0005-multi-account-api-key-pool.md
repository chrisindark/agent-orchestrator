# ADR 0005: Multi-Account API Key Pool

## Status
Accepted (2027-01-01)

## Context
The runner supports `max_parallel_repos: 2`, so two repo workers can be active at
once, but `proxy.py` serialized **all** upstream HTTP calls behind one global
`asyncio.Lock` and one TokenRouter API key. Free-tier limits are per account, so
the developer created a second TokenRouter account/key to double the available
rate-limit and concurrency budget. The proxy had no way to use it: adding the key
as a second OpenCode provider would still funnel through the global lock and
would not distribute load or fail over between accounts.

## Decision
1. **Key pool per provider.** Keys are collected from `<PREFIX>_API_KEY` plus
   optional `<PREFIX>_API_KEY_2`, `_3`, … and/or a comma-separated
   `<PREFIX>_API_KEYS` (`TOKENROUTER_*`, with the same convention available for
   `OPENROUTER_*` / `GROQ_*`).
2. **Per-key concurrency state.** Each key owns an `asyncio.Lock`,
   `last_request_at` spacing timestamp, account-level `cooldown_until`, and
   request/success/429 counters (`KEY_POOLS`). `acquire_key_state()` round-robins
   to an unlocked, non-cooling key; a single-key pool behaves exactly like the
   old global lock.
3. **Account-level failover for every provider.** On a 429 the used key gets an
   account-level cooldown. Patient TokenRouter retries rotate to a healthy
   alternate key with a short sleep instead of the full same-account backoff.
   Fail-fast OpenRouter/Groq requests rotate through every currently-healthy
   pool key **within the same incoming request**; only when all configured
   accounts are exhausted does the proxy set the per-model cooldown and return
   429 to the runner (preserving the old single-key behavior). Stale pool state
   for keys removed from configuration is ignored when choosing alternates.
4. **Observability.** `GET /health` adds `key_count` and a masked `keys[]`
   array (masked key, in-flight, cooldown, counters); secrets are never logged.
5. **No client/config change.** OpenCode still points at the single local
   `tokenrouter-local` provider with `apiKey: local-proxy`; the real account
   keys live only in the orchestrator `.env`.

## Consequences
- With two keys and two active repo workers, two LLM calls can be in flight
  concurrently against two independent free-tier buckets, and a 429 on one
  account no longer blocks work that the other account can serve.
- The global "one request at a time" guarantee is intentionally relaxed to
  "one request at a time per account key"; operators with one key see no
  behavior change.
- Rate-limit fairness across keys is best-effort round-robin, not weighted;
  accounts with different limits are treated equally.
- Key cooldown state is in-memory and resets with the proxy (same trade-off as
  existing proxy cooldowns); runner-side model cooldowns remain persisted.
- Adding more accounts (TokenRouter, OpenRouter, or Groq) is an `.env`-only
  change and needs no code or OpenCode model edits.
- Fail-fast rotation consumes one upstream attempt per healthy account inside a
  single client request; with all accounts limited, the runner still receives a
  fast 429 and applies its own model/provider fallback and wait-and-retry.
