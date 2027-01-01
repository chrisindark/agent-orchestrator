from __future__ import annotations

import asyncio
import contextlib
import io
import json
import os
import pathlib
import sys
import time
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TOKENROUTER_API_KEY", "test-key")
os.environ.setdefault("OPENROUTER_API_KEY", "test-openrouter-key")
os.environ.setdefault("GROQ_API_KEY", "test-groq-key")
# Isolate multi-account pool extras from the developer's real .env; individual
# tests override these via mock.patch.dict.
for _pool_var in (
    "TOKENROUTER_API_KEY_2", "TOKENROUTER_API_KEY_3", "TOKENROUTER_API_KEYS",
    "OPENROUTER_API_KEY_2", "OPENROUTER_API_KEY_3", "OPENROUTER_API_KEYS",
    "GROQ_API_KEY_2", "GROQ_API_KEY_3", "GROQ_API_KEYS",
):
    os.environ.setdefault(_pool_var, "")

try:
    import httpx  # noqa: E402
    import proxy  # noqa: E402
    from fastapi.testclient import TestClient  # noqa: E402
except (ImportError, RuntimeError) as exc:  # optional server deps may be absent
    proxy = None  # type: ignore[assignment]
    httpx = None  # type: ignore[assignment]
    TestClient = None  # type: ignore[assignment]
    PROXY_IMPORT_ERROR: Exception | None = exc
else:
    PROXY_IMPORT_ERROR = None


@unittest.skipIf(proxy is None, f"proxy dependencies unavailable: {PROXY_IMPORT_ERROR}")
class TestProxyHelpers(unittest.TestCase):
    def test_parse_retry_after(self) -> None:
        self.assertEqual(proxy.parse_retry_after("5", 300.0), 5.0)
        self.assertEqual(proxy.parse_retry_after("0.2", 300.0), 1.0)
        self.assertEqual(proxy.parse_retry_after("-3", 300.0), 1.0)
        self.assertEqual(proxy.parse_retry_after("not-a-number", 300.0), 300.0)
        self.assertEqual(proxy.parse_retry_after("not-a-number", 0.0), 1.0)
        self.assertEqual(proxy.parse_retry_after(None, 300.0), 300.0)

    def test_compute_wait_bounds_and_jitter(self) -> None:
        for attempt in range(8):
            for _ in range(25):
                wait = proxy.compute_wait(attempt, None)
                self.assertGreaterEqual(wait, 0.5)
                self.assertLessEqual(wait, proxy.MAX_WAIT_SEC)

    def test_compute_wait_retry_after(self) -> None:
        self.assertEqual(proxy.compute_wait(0, "5"), 5.0)
        self.assertEqual(proxy.compute_wait(0, "0.2"), 1.0)
        self.assertEqual(proxy.compute_wait(0, "999"), proxy.MAX_WAIT_SEC)
        # Non-numeric Retry-After falls back to backoff + jitter
        wait = proxy.compute_wait(0, "invalid")
        self.assertGreaterEqual(wait, 0.5)
        self.assertLessEqual(wait, proxy.MAX_WAIT_SEC)

    def test_extract_usage_openai_cached(self) -> None:
        usage, keys = proxy.extract_usage(
            {
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 100,
                    "total_tokens": 1100,
                    "prompt_tokens_details": {"cached_tokens": 800},
                    "completion_tokens_details": {"reasoning_tokens": 40},
                }
            }
        )
        self.assertEqual(
            usage,
            {"input": 200, "cache_read": 800, "output": 100, "reasoning": 40, "total": 1100},
        )
        self.assertIn("prompt_tokens", keys)

    def test_extract_usage_deepseek_hit_and_miss(self) -> None:
        usage, keys = proxy.extract_usage(
            {
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 50,
                    "total_tokens": 1050,
                    "prompt_cache_hit_tokens": 750,
                    "prompt_cache_miss_tokens": 250,
                }
            }
        )
        self.assertEqual(
            usage,
            {"input": 250, "cache_read": 750, "output": 50, "reasoning": 0, "total": 1050},
        )
        self.assertIn("prompt_cache_hit_tokens", keys)

    def test_extract_usage_deepseek_hit_without_miss(self) -> None:
        usage, _ = proxy.extract_usage(
            {
                "usage": {
                    "prompt_tokens": 1000,
                    "completion_tokens": 50,
                    "total_tokens": 1050,
                    "prompt_cache_hit_tokens": 700,
                }
            }
        )
        self.assertEqual(
            usage,
            {"input": 300, "cache_read": 700, "output": 50, "reasoning": 0, "total": 1050},
        )

    def test_extract_usage_anthropic_style(self) -> None:
        usage, _ = proxy.extract_usage(
            {
                "usage": {
                    "input_tokens": 1000,
                    "output_tokens": 80,
                    "cache_read_input_tokens": 600,
                }
            }
        )
        self.assertEqual(
            usage,
            {"input": 400, "cache_read": 600, "output": 80, "reasoning": 0, "total": 1080},
        )

    def test_extract_usage_missing_or_invalid(self) -> None:
        self.assertEqual(proxy.extract_usage({}), (None, []))
        self.assertEqual(proxy.extract_usage({"usage": "bad"}), (None, []))
        self.assertEqual(proxy.extract_usage(None), (None, []))

    def test_parse_request_meta(self) -> None:
        body = json.dumps(
            {
                "model": "deepseek/deepseek-v4.1-flash-1214-free",
                "stream": True,
                "tools": [
                    {"type": "function", "function": {"name": "shell"}},
                    {"type": "function", "function": {"name": "repowise_search_codebase"}},
                    {"type": "function", "function": {"name": "shell"}},
                    {"name": "read"},
                ],
            }
        ).encode()
        is_stream, model, tools = proxy.parse_request_meta(body)
        self.assertTrue(is_stream)
        self.assertEqual(model, "deepseek/deepseek-v4.1-flash-1214-free")
        self.assertEqual(tools, ("read", "repowise_search_codebase", "shell"))

        self.assertEqual(proxy.parse_request_meta(b""), (False, None, ()))
        self.assertEqual(proxy.parse_request_meta(b"{bad json"), (False, None, ()))


@unittest.skipIf(proxy is None, f"proxy dependencies unavailable: {PROXY_IMPORT_ERROR}")
class TestProxyRoutingAndCooldowns(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(proxy.app)
        now = time.monotonic()
        for name in proxy.PROVIDERS:
            proxy.provider_stats[name] = {
                "total_requests": 0,
                "total_success": 0,
                "total_429": 0,
                "model_cooldowns": {},
            }
        # Key-pool state is module-global and keyed by key string; reset it so
        # keys patched in other test classes cannot leak as "alternate accounts".
        proxy.KEY_POOLS.clear()
        proxy._KEY_CURSORS.clear()
        # Never sleep for spacing in tests and keep cooldown timestamps sane.
        self._patches = [
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 0.0),
            mock.patch.object(proxy, "last_request_at", now - 60.0),
            mock.patch.object(proxy, "ENFORCE_FREE_ONLY", True),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        self.addCleanup(self.client.close)

    def _ok_response(self) -> object:
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-test",
                "usage": {
                    "prompt_tokens": 12,
                    "completion_tokens": 3,
                    "total_tokens": 15,
                },
            },
        )

    def _post(self, path: str, model: str) -> object:
        return self.client.post(
            path,
            json={
                "model": model,
                "stream": False,
                "messages": [{"role": "user", "content": "hi"}],
            },
        )

    def test_free_only_rejects_non_free_models_on_tokenrouter_and_openrouter(self) -> None:
        with mock.patch.object(
            proxy.client, "request", new=mock.AsyncMock(return_value=self._ok_response())
        ) as wrapped:
            for provider_path, model in (
                ("/v1/chat/completions", "meta/llama-3-70b-instruct"),
                ("/providers/openrouter/v1/chat/completions", "openai/gpt-4o"),
            ):
                resp = self._post(provider_path, model)
                self.assertEqual(resp.status_code, 403)
                self.assertEqual(resp.json()["error"]["type"], "free_only_guard")
                self.assertIn("ENFORCE_FREE_ONLY=1 blocked non-free model", resp.json()["error"]["message"])
            self.assertEqual(wrapped.call_count, 0)

    def test_free_only_allows_dash_and_colon_free_suffixes(self) -> None:
        with mock.patch.object(
            proxy.client, "request", new=mock.AsyncMock(return_value=self._ok_response())
        ) as wrapped:
            resp = self._post("/v1/chat/completions", "deepseek/deepseek-v4.1-flash-1214-free")
            self.assertEqual(resp.status_code, 200)

            resp = self._post(
                "/providers/openrouter/v1/chat/completions",
                "meta-llama/llama-3.3-70b-instruct:free",
            )
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(wrapped.call_count, 2)
            first_call, second_call = wrapped.call_args_list
            self.assertIn(
                b"deepseek/deepseek-v4.1-flash-1214-free", first_call.kwargs["content"]
            )
            self.assertIn("https://api.tokenrouter.com/v1/chat/completions", first_call.args[1])
            self.assertIn(b"meta-llama/llama-3.3-70b-instruct:free", second_call.kwargs["content"])
            self.assertIn("https://openrouter.ai/api/v1/chat/completions", second_call.args[1])

    def test_free_only_guard_can_be_disabled(self) -> None:
        with (
            mock.patch.object(proxy, "ENFORCE_FREE_ONLY", False),
            mock.patch.object(
                proxy.client, "request", new=mock.AsyncMock(return_value=self._ok_response())
            ) as wrapped,
        ):
            resp = self._post("/v1/chat/completions", "paid/model")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(wrapped.call_count, 1)

    def test_groq_allows_models_without_free_suffix(self) -> None:
        with mock.patch.object(
            proxy.client, "request", new=mock.AsyncMock(return_value=self._ok_response())
        ) as wrapped:
            resp = self._post("/providers/groq/v1/chat/completions", "llama3-8b-8192")
            self.assertEqual(resp.status_code, 200)
            self.assertEqual(wrapped.call_count, 1)

    def test_openrouter_fail_fast_429_enters_cooldown(self) -> None:
        upstream_429 = httpx.Response(
            429,
            headers={"retry-after": "7"},
            json={"error": {"message": "rate limited"}},
        )
        with mock.patch.object(
            proxy.client, "request", new=mock.AsyncMock(return_value=upstream_429)
        ) as wrapped:
            resp = self._post(
                "/providers/openrouter/v1/chat/completions",
                "meta-llama/llama-3.3-70b-instruct:free",
            )
            self.assertEqual(resp.status_code, 429)
            self.assertEqual(resp.headers.get("Retry-After"), "7")
            self.assertEqual(resp.json()["error"]["type"], "proxy_provider_cooldown")
            self.assertEqual(proxy.provider_stats["openrouter"]["total_429"], 1)
            self.assertGreater(
                proxy.provider_stats["openrouter"]["model_cooldowns"][
                    "meta-llama/llama-3.3-70b-instruct:free"
                ],
                time.monotonic(),
            )
            self.assertEqual(wrapped.call_count, 1)

            # Subsequent request is rejected locally without touching upstream.
            resp2 = self._post(
                "/providers/openrouter/v1/chat/completions",
                "meta-llama/llama-3.3-70b-instruct:free",
            )
            self.assertEqual(resp2.status_code, 429)
            self.assertEqual(resp2.json()["error"]["type"], "proxy_provider_cooldown")
            self.assertIn("hard-429 cooldown", resp2.json()["error"]["message"])
            self.assertEqual(wrapped.call_count, 1)

    def test_openrouter_cooldown_is_per_model_not_per_provider(self) -> None:
        upstream_429 = httpx.Response(
            429,
            headers={"retry-after": "30"},
            json={"error": {"message": "rate limited"}},
        )
        with mock.patch.object(
            proxy.client,
            "request",
            new=mock.AsyncMock(side_effect=[upstream_429, self._ok_response()]),
        ) as wrapped:
            resp = self._post(
                "/providers/openrouter/v1/chat/completions",
                "meta-llama/llama-3.3-70b-instruct:free",
            )
            self.assertEqual(resp.status_code, 429)

            # A sibling model on the same provider still reaches upstream.
            resp2 = self._post(
                "/providers/openrouter/v1/chat/completions",
                "nvidia/nemotron-3-nano-omni-30b-a3b-reasoning:free",
            )
            self.assertEqual(resp2.status_code, 200)
            self.assertEqual(wrapped.call_count, 2)

            # The cooled-down model stays blocked locally.
            resp3 = self._post(
                "/providers/openrouter/v1/chat/completions",
                "meta-llama/llama-3.3-70b-instruct:free",
            )
            self.assertEqual(resp3.status_code, 429)
            self.assertEqual(wrapped.call_count, 2)

    def test_groq_fail_fast_429_uses_default_cooldown(self) -> None:
        with (
            mock.patch.object(proxy, "PROVIDER_COOLDOWN_SEC", 123.0),
            mock.patch.object(
                proxy.client,
                "request",
                new=mock.AsyncMock(
                    return_value=httpx.Response(
                        429, json={"error": {"message": "rate limited"}}
                    )
                ),
            ) as wrapped,
        ):
            before = time.monotonic()
            resp = self._post("/providers/groq/v1/chat/completions", "llama3-8b-8192")
            self.assertEqual(resp.status_code, 429)
            self.assertEqual(resp.headers.get("Retry-After"), "123")
            self.assertEqual(resp.json()["error"]["type"], "proxy_provider_cooldown")
            self.assertGreaterEqual(
                proxy.provider_stats["groq"]["model_cooldowns"]["llama3-8b-8192"],
                before + 120.0,
            )
            self.assertEqual(wrapped.call_count, 1)

            resp2 = self._post("/providers/groq/v1/chat/completions", "llama3-8b-8192")
            self.assertEqual(resp2.status_code, 429)
            self.assertEqual(resp2.json()["error"]["type"], "proxy_provider_cooldown")
            self.assertEqual(wrapped.call_count, 1)

    def test_tokenrouter_429_retries_instead_of_cooldown(self) -> None:
        with (
            mock.patch.object(proxy, "MAX_ATTEMPTS", 1),
            mock.patch.object(
                proxy.client,
                "request",
                new=mock.AsyncMock(
                    return_value=httpx.Response(
                        429,
                        headers={"retry-after": "5"},
                        json={"error": {"message": "rate limited"}},
                    )
                ),
            ) as wrapped,
        ):
            resp = self._post(
                "/v1/chat/completions", "deepseek/deepseek-v4.1-flash-1214-free"
            )
            self.assertEqual(resp.status_code, 503)
            self.assertEqual(resp.json()["error"]["type"], "proxy_max_attempts")
            self.assertEqual(proxy.provider_stats["tokenrouter"]["total_429"], 1)
            self.assertEqual(proxy.provider_stats["tokenrouter"]["model_cooldowns"], {})
            self.assertEqual(wrapped.call_count, 1)

    def test_unknown_and_unconfigured_provider(self) -> None:
        resp = self._post("/providers/unknown/v1/chat/completions", "any-model")
        self.assertEqual(resp.status_code, 404)
        self.assertEqual(resp.json()["error"]["type"], "unknown_provider")

        with mock.patch.dict(proxy.PROVIDERS["groq"], {"api_key": ""}):
            resp2 = self._post("/providers/groq/v1/chat/completions", "llama3-8b-8192")
        self.assertEqual(resp2.status_code, 503)
        self.assertEqual(resp2.json()["error"]["type"], "provider_unconfigured")

    def test_non_stream_error_passthrough_and_malformed_json(self) -> None:
        with mock.patch.object(
            proxy.client,
            "request",
            new=mock.AsyncMock(return_value=httpx.Response(400, json={"error": "bad"})),
        ):
            resp = self._post("/v1/chat/completions", "deepseek/demo-free")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {"error": "bad"})

        with mock.patch.object(
            proxy.client,
            "request",
            new=mock.AsyncMock(
                return_value=httpx.Response(
                    200, content=b"not json", headers={"content-type": "application/json"}
                )
            ),
        ):
            resp2 = self._post("/v1/chat/completions", "deepseek/demo-free")
        self.assertEqual(resp2.status_code, 200)
        self.assertEqual(resp2.content, b"not json")

    def test_retryable_error_then_success_prints_retry_and_sleeps(self) -> None:
        with (
            mock.patch.object(proxy, "MAX_ATTEMPTS", 2),
            mock.patch.object(
                proxy.client,
                "request",
                new=mock.AsyncMock(
                    side_effect=[
                        httpx.Response(503, json={"error": "busy"}),
                        self._ok_response(),
                    ]
                ),
            ),
            mock.patch.object(proxy.asyncio, "sleep", new=mock.AsyncMock()) as sleep,
        ):
            resp = self._post("/v1/chat/completions", "deepseek/demo-free")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(proxy.stats["last_error"], None)
        sleep.assert_awaited_once()

    def test_http_error_retries_until_max_attempts(self) -> None:
        with (
            mock.patch.object(proxy, "MAX_ATTEMPTS", 1),
            mock.patch.object(
                proxy.client,
                "request",
                new=mock.AsyncMock(side_effect=httpx.ConnectError("boom")),
            ),
        ):
            resp = self._post("/v1/chat/completions", "deepseek/demo-free")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["type"], "proxy_max_attempts")
        self.assertIn("ConnectError", resp.json()["error"]["message"])

    def test_streaming_success_records_usage_and_closes(self) -> None:
        usage1 = {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 15}
        usage2 = {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5}
        first = f'data: {json.dumps({"choices": [], "usage": usage1})}\n\n'.encode()
        trailing = f'data: {json.dumps({"usage": usage2})}'.encode()
        fake = _FakeStreamResponse(
            200, [first, trailing], {"content-type": "text/event-stream"}
        )
        before = proxy.stats["usage_requests"]
        with (
            mock.patch.object(proxy.client, "build_request", return_value=object()) as build,
            mock.patch.object(
                proxy.client, "send", new=mock.AsyncMock(return_value=fake)
            ),
        ):
            resp = self.client.post(
                "/v1/chat/completions",
                json={"model": "deepseek/demo-free", "stream": True, "messages": []},
            )
        self.assertEqual(resp.status_code, 200)
        self.assertIn(b"choices", resp.content)
        build.assert_called_once()
        self.assertTrue(fake.closed)
        self.assertEqual(proxy.stats["usage_requests"], before + 1)
        self.assertEqual(
            proxy.stats["last_tokens"],
            {"input": 4, "cache_read": 0, "output": 1, "reasoning": 0, "total": 5},
        )

    def test_streaming_error_passthrough(self) -> None:
        fake = _FakeStreamResponse(
            400, [b'{"error":"bad stream"}'], {"content-type": "application/json"}
        )
        with (
            mock.patch.object(proxy.client, "build_request", return_value=object()),
            mock.patch.object(
                proxy.client, "send", new=mock.AsyncMock(return_value=fake)
            ),
        ):
            resp = self.client.post(
                "/v1/chat/completions",
                json={"model": "deepseek/demo-free", "stream": True, "messages": []},
            )
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.json(), {"error": "bad stream"})
        self.assertTrue(fake.closed)

    def test_streaming_openrouter_fail_fast_429_enters_cooldown(self) -> None:
        fake = _FakeStreamResponse(
            429,
            [b'{"error":"rate limited"}'],
            {"content-type": "application/json", "retry-after": "3"},
        )
        with (
            mock.patch.object(proxy.client, "build_request", return_value=object()),
            mock.patch.object(
                proxy.client, "send", new=mock.AsyncMock(return_value=fake)
            ),
        ):
            resp = self.client.post(
                "/providers/openrouter/v1/chat/completions",
                json={"model": "meta/llama:free", "stream": True, "messages": []},
            )
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.json()["error"]["type"], "proxy_provider_cooldown")
        self.assertTrue(fake.closed)

    def test_streaming_429_retries_until_max_attempts(self) -> None:
        fake = _FakeStreamResponse(
            429,
            [b'{"error":"rate limited"}'],
            {"content-type": "application/json", "retry-after": "2"},
        )
        with (
            mock.patch.object(proxy, "MAX_ATTEMPTS", 1),
            mock.patch.object(proxy.client, "build_request", return_value=object()),
            mock.patch.object(
                proxy.client, "send", new=mock.AsyncMock(return_value=fake)
            ),
        ):
            resp = self.client.post(
                "/v1/chat/completions",
                json={"model": "deepseek/demo-free", "stream": True, "messages": []},
            )
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["type"], "proxy_max_attempts")
        self.assertEqual(proxy.provider_stats["tokenrouter"]["total_429"], 1)


class _FakeStreamResponse:
    def __init__(
        self,
        status_code: int,
        chunks: list[bytes],
        headers: dict[str, str] | None = None,
    ) -> None:
        self.status_code = status_code
        self._chunks = chunks
        self.headers = httpx.Headers(headers or {})
        self.closed = False

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk

    async def aread(self) -> bytes:
        return b"".join(self._chunks)

    async def aclose(self) -> None:
        self.closed = True


@unittest.skipIf(proxy is None, f"proxy dependencies unavailable: {PROXY_IMPORT_ERROR}")
class TestApiKeyPool(unittest.TestCase):
    def setUp(self) -> None:
        proxy.KEY_POOLS.pop("tokenrouter", None)
        proxy._KEY_CURSORS.pop("tokenrouter", None)

    def test_configured_keys_primary_numbered_and_csv(self) -> None:
        pcfg = {"api_key": "primary-key"}
        env = {
            "TOKENROUTER_API_KEY_2": "second-key",
            "TOKENROUTER_API_KEYS": "csv-key,primary-key",
        }
        with mock.patch.dict(os.environ, env, clear=False):
            keys = proxy._configured_keys("tokenrouter", pcfg)
        self.assertEqual(keys, ["primary-key", "csv-key", "second-key"])

    def test_acquire_round_robin_skips_cooling_key(self) -> None:
        pcfg = {"api_key": "k1"}

        async def scenario() -> None:
            with mock.patch.dict(os.environ, {"TOKENROUTER_API_KEY_2": "k2"}, clear=False):
                first = await proxy.acquire_key_state("tokenrouter", pcfg)
                second = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertEqual(first["key"], "k1")
                self.assertEqual(second["key"], "k2")
                first["cooldown_until"] = time.monotonic() + 60
                third = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertEqual(third["key"], "k2")

        asyncio.run(scenario())

    def test_429_fails_over_to_second_key_and_uses_both_auth_headers(self) -> None:
        pcfg = proxy.PROVIDERS["tokenrouter"]
        upstream_429 = httpx.Response(
            429, headers={"retry-after": "1"}, json={"error": {"message": "rate limited"}}
        )
        upstream_ok = httpx.Response(
            200,
            json={
                "id": "chatcmpl-pool",
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                "choices": [{"message": {"content": "ok"}}],
            },
        )
        env = {"TOKENROUTER_API_KEY_2": "test-key-two"}
        seen_auth: list[str] = []

        async def fake_request(method: str, url: str, headers: dict, content: bytes):
            # Snapshot: the proxy mutates the same headers dict per key.
            seen_auth.append(headers["Authorization"])
            return upstream_429 if len(seen_auth) == 1 else upstream_ok

        with (
            mock.patch.dict(os.environ, env, clear=False),
            mock.patch.object(proxy, "MAX_ATTEMPTS", 3),
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 0.0),
            mock.patch("asyncio.sleep", new=mock.AsyncMock()),
            mock.patch.object(proxy.client, "request", new=fake_request),
        ):
            proxy.KEY_POOLS.pop("tokenrouter", None)
            client = TestClient(proxy.app)
            resp = client.post(
                "/v1/chat/completions",
                json={
                    "model": "deepseek/deepseek-v4.1-flash-1214-free",
                    "stream": False,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(seen_auth), 2)
        self.assertEqual(seen_auth, ["Bearer test-key", "Bearer test-key-two"])
        pool = proxy.KEY_POOLS["tokenrouter"]
        self.assertEqual(pool["test-key"]["rate_limited"], 1)
        self.assertEqual(pool["test-key-two"]["success"], 1)

    def test_fail_fast_openrouter_rotates_to_second_key(self) -> None:
        upstream_429 = httpx.Response(
            429, headers={"retry-after": "1"}, json={"error": {"message": "rate limited"}}
        )
        upstream_ok = httpx.Response(
            200,
            json={
                "id": "chatcmpl-or-pool",
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                "choices": [{"message": {"content": "ok"}}],
            },
        )
        seen_auth: list[str] = []

        async def fake_request(method: str, url: str, headers: dict, content: bytes):
            seen_auth.append(headers["Authorization"])
            return upstream_429 if len(seen_auth) == 1 else upstream_ok

        with (
            mock.patch.dict(os.environ, {"OPENROUTER_API_KEY_2": "test-openrouter-key-two"}, clear=False),
            mock.patch.object(proxy, "MAX_ATTEMPTS", 3),
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 0.0),
            mock.patch("asyncio.sleep", new=mock.AsyncMock()),
            mock.patch.object(proxy.client, "request", new=fake_request),
        ):
            proxy.KEY_POOLS.pop("openrouter", None)
            proxy.provider_stats["openrouter"]["model_cooldowns"] = {}
            client = TestClient(proxy.app)
            resp = client.post(
                "/providers/openrouter/v1/chat/completions",
                json={
                    "model": "google/gemma-4-31b-it:free",
                    "stream": False,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        self.assertEqual(len(seen_auth), 2)
        self.assertEqual(
            seen_auth, ["Bearer test-openrouter-key", "Bearer test-openrouter-key-two"]
        )
        # Successful rotation must not park the model globally.
        self.assertEqual(proxy.provider_stats["openrouter"]["model_cooldowns"], {})
        pool = proxy.KEY_POOLS["openrouter"]
        self.assertEqual(pool["test-openrouter-key"]["rate_limited"], 1)
        self.assertEqual(pool["test-openrouter-key-two"]["success"], 1)

    def test_fail_fast_openrouter_all_keys_limited_returns_429(self) -> None:
        upstream_429 = httpx.Response(
            429, headers={"retry-after": "9"}, json={"error": {"message": "rate limited"}}
        )
        with (
            mock.patch.dict(os.environ, {"OPENROUTER_API_KEY_2": "or-key-two"}, clear=False),
            mock.patch.object(proxy, "MAX_ATTEMPTS", 5),
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 0.0),
            mock.patch("asyncio.sleep", new=mock.AsyncMock()),
            mock.patch.object(proxy.client, "request", new=mock.AsyncMock(return_value=upstream_429)),
        ):
            proxy.KEY_POOLS.pop("openrouter", None)
            proxy.provider_stats["openrouter"]["model_cooldowns"] = {}
            client = TestClient(proxy.app)
            resp = client.post(
                "/providers/openrouter/v1/chat/completions",
                json={
                    "model": "google/gemma-4-31b-it:free",
                    "stream": False,
                    "messages": [{"role": "user", "content": "hi"}],
                },
            )
        self.assertEqual(resp.status_code, 429)
        self.assertEqual(resp.json()["error"]["type"], "proxy_provider_cooldown")
        self.assertIn(
            "google/gemma-4-31b-it:free",
            proxy.provider_stats["openrouter"]["model_cooldowns"],
        )

    def test_groq_and_openrouter_numbered_keys_collected(self) -> None:
        with mock.patch.dict(
            os.environ,
            {"GROQ_API_KEY_2": "groq-two", "OPENROUTER_API_KEY_3": "or-three"},
            clear=False,
        ):
            groq_keys = proxy._configured_keys("groq", proxy.PROVIDERS["groq"])
            or_keys = proxy._configured_keys("openrouter", proxy.PROVIDERS["openrouter"])
        self.assertEqual(groq_keys[0], "test-groq-key")
        self.assertIn("groq-two", groq_keys)
        self.assertEqual(or_keys[0], "test-openrouter-key")
        self.assertIn("or-three", or_keys)

    def test_extract_task_id_from_coder_and_reviewer_prompts(self) -> None:
        coder_body = json.dumps(
            {"messages": [{"role": "user", "content": "TASK ID: hotel-pms-m0-2\nTITLE: x"}]}
        ).encode()
        reviewer_body = json.dumps(
            {
                "messages": [
                    {
                        "role": "user",
                        "content": "Review changes for task cost-on-write-usage-logging on branch 'staging': ...",
                    }
                ]
            }
        ).encode()
        self.assertEqual(proxy.extract_task_id(coder_body), "hotel-pms-m0-2")
        self.assertEqual(proxy.extract_task_id(reviewer_body), "cost-on-write-usage-logging")
        self.assertIsNone(proxy.extract_task_id(b'{"messages":[]}'))
        self.assertIsNone(proxy.extract_task_id(b""))

    def test_key_tag_numbers_pool_position(self) -> None:
        with mock.patch.dict(os.environ, {"TOKENROUTER_API_KEY_2": "second-key"}, clear=False):
            tag1 = proxy.key_tag_for("tokenrouter", proxy.PROVIDERS["tokenrouter"], "test-key")
            tag2 = proxy.key_tag_for("tokenrouter", proxy.PROVIDERS["tokenrouter"], "second-key")
        self.assertTrue(tag1.startswith("key#1/2("), tag1)
        self.assertTrue(tag2.startswith("key#2/2("), tag2)

    def test_request_log_includes_task_and_key_tag(self) -> None:
        upstream_ok = httpx.Response(
            200,
            json={
                "id": "chatcmpl-log",
                "usage": {"prompt_tokens": 5, "completion_tokens": 2, "total_tokens": 7},
                "choices": [{"message": {"content": "ok"}}],
            },
        )
        buf = io.StringIO()
        with (
            mock.patch.dict(
                os.environ,
                {"TOKENROUTER_API_KEY_2": "", "TOKENROUTER_API_KEYS": ""},
                clear=False,
            ),
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 0.0),
            mock.patch.object(proxy.client, "request", new=mock.AsyncMock(return_value=upstream_ok)),
            contextlib.redirect_stdout(buf),
        ):
            client = TestClient(proxy.app)
            resp = client.post(
                "/v1/chat/completions",
                json={
                    "model": "deepseek/deepseek-v4.1-flash-1214-free",
                    "stream": False,
                    "messages": [{"role": "user", "content": "TASK ID: demo-task-1\nDo it"}],
                },
            )
        self.assertEqual(resp.status_code, 200, resp.text)
        out = buf.getvalue()
        self.assertIn("task=demo-task-1", out)
        self.assertIn("key#1/1", out)

    def test_health_reports_key_count_and_masked_keys(self) -> None:
        with mock.patch.dict(os.environ, {"TOKENROUTER_API_KEY_2": "secret-key-two"}, clear=False):
            proxy.KEY_POOLS.pop("tokenrouter", None)
            client = TestClient(proxy.app)
            health = client.get("/health").json()
        tr = health["providers"]["tokenrouter"]
        self.assertEqual(tr["key_count"], 2)
        self.assertEqual([k["key"] for k in tr["keys"]], ["tes…-key", "sec…-two"])
        self.assertTrue(all("secret" not in k["key"] and "test-key" != k["key"] for k in tr["keys"]))


if __name__ == "__main__":
    unittest.main()
