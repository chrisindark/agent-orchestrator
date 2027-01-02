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
# tests override these via mock.patch.dict. _configured_keys() scans numbered
# keys up to _20, so isolate every slot the pool can discover.
for _pool_prefix in ("TOKENROUTER", "OPENROUTER", "GROQ"):
    os.environ.setdefault(f"{_pool_prefix}_API_KEYS", "")
    # Isolate legacy fallback resolution from any per-provider spacing in .env.
    os.environ[f"{_pool_prefix}_MIN_INTERVAL_SEC"] = ""
    for _idx in range(2, 21):
        os.environ.setdefault(f"{_pool_prefix}_API_KEY_{_idx}", "")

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

            # The model cooldown is per-model: once the account-level key
            # cooldown expires, a sibling model on the same provider still
            # reaches upstream.
            proxy.KEY_POOLS["openrouter"]["test-openrouter-key"]["cooldown_until"] = 0.0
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

    def test_single_key_pool_cooldown_blocks_dispatch(self) -> None:
        # Patient provider (tokenrouter): a cooling single key is never sent to,
        # and the request gets a deterministic cooldown/503 response.
        st = asyncio.run(
            proxy.acquire_key_state("tokenrouter", proxy.PROVIDERS["tokenrouter"])
        )
        self.assertIsNotNone(st)
        st["cooldown_until"] = time.monotonic() + 120
        with mock.patch.object(proxy.client, "request", new=mock.AsyncMock()) as wrapped:
            resp = self._post("/v1/chat/completions", "deepseek/demo-free")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["type"], "proxy_provider_cooldown")
        self.assertGreater(int(resp.headers.get("Retry-After", "0")), 0)
        self.assertEqual(wrapped.call_count, 0)

        # Fail-fast provider (openrouter): same single-key cooldown returns 429
        # with Retry-After and records the per-model cooldown.
        ost = asyncio.run(
            proxy.acquire_key_state("openrouter", proxy.PROVIDERS["openrouter"])
        )
        self.assertIsNotNone(ost)
        ost["cooldown_until"] = time.monotonic() + 120
        with mock.patch.object(proxy.client, "request", new=mock.AsyncMock()) as wrapped:
            resp2 = self._post(
                "/providers/openrouter/v1/chat/completions",
                "meta-llama/llama-3.3-70b-instruct:free",
            )
        self.assertEqual(resp2.status_code, 429)
        self.assertEqual(resp2.json()["error"]["type"], "proxy_provider_cooldown")
        self.assertGreater(int(resp2.headers.get("Retry-After", "0")), 0)
        self.assertEqual(wrapped.call_count, 0)
        self.assertIn(
            "meta-llama/llama-3.3-70b-instruct:free",
            proxy.provider_stats["openrouter"]["model_cooldowns"],
        )

    def test_all_keys_cooling_multi_key_pool_blocks_dispatch(self) -> None:
        env = {"TOKENROUTER_API_KEY_2": "test-key-two"}
        with mock.patch.dict(os.environ, env, clear=False):
            async def cool_all() -> None:
                for _ in range(2):
                    st = await proxy.acquire_key_state(
                        "tokenrouter", proxy.PROVIDERS["tokenrouter"]
                    )
                    self.assertIsNotNone(st)
                    st["cooldown_until"] = time.monotonic() + 120

            asyncio.run(cool_all())
            with mock.patch.object(
                proxy, "MAX_WAIT_SEC", 10.0
            ), mock.patch.object(proxy.client, "request", new=mock.AsyncMock()) as wrapped:
                resp = self._post("/v1/chat/completions", "deepseek/demo-free")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["type"], "proxy_provider_cooldown")
        self.assertGreater(int(resp.headers.get("Retry-After", "0")), 0)
        self.assertEqual(wrapped.call_count, 0)

    def test_max_attempts_429_records_key_cooldown_before_503(self) -> None:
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
            resp = self._post("/v1/chat/completions", "deepseek/demo-free")
        self.assertEqual(resp.status_code, 503)
        self.assertEqual(resp.json()["error"]["type"], "proxy_max_attempts")
        self.assertEqual(wrapped.call_count, 1)
        ks = proxy.KEY_POOLS["tokenrouter"]["test-key"]
        self.assertGreater(ks["cooldown_until"], time.monotonic())
        health = self.client.get("/health").json()
        key_health = health["providers"]["tokenrouter"]["keys"][0]
        self.assertGreater(key_health["cooldown_remaining_sec"], 0)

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


class _GatedStreamResponse(_FakeStreamResponse):
    """Fake upstream stream that pauses after its first chunk until released."""

    def __init__(
        self,
        status_code: int,
        chunks: list[bytes],
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code, chunks, headers)
        self.gate = asyncio.Event()

    async def aiter_bytes(self):
        for index, chunk in enumerate(self._chunks):
            if index == 1:
                await self.gate.wait()
            yield chunk


class _FailingStreamResponse(_FakeStreamResponse):
    def __init__(
        self,
        status_code: int,
        chunks: list[bytes],
        error: Exception,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(status_code, chunks, headers)
        self._error = error

    async def aiter_bytes(self):
        for chunk in self._chunks:
            yield chunk
        raise self._error


class _StreamRequest:
    method = "POST"
    headers = {"content-type": "application/json", "accept": "text/event-stream"}

    def __init__(self, stream: bool = True) -> None:
        self._body = json.dumps(
            {
                "model": "deepseek/demo-free",
                "stream": stream,
                "messages": [{"role": "user", "content": "hi"}],
            }
        ).encode()

    async def body(self) -> bytes:
        return self._body


@unittest.skipIf(proxy is None, f"proxy dependencies unavailable: {PROXY_IMPORT_ERROR}")
class TestAdaptiveProviderRateLimits(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(proxy.app)
        self.addCleanup(self.client.close)
        self._state_snapshot = {
            name: dict(state) for name, state in proxy.PROVIDER_ADAPTIVE_STATE.items()
        }
        self._provider_min_snapshot = dict(proxy.PROVIDER_MIN_INTERVAL_SEC)
        self._provider_stats_snapshot = {
            name: {
                "total_requests": p["total_requests"],
                "total_success": p["total_success"],
                "total_429": p["total_429"],
                "model_cooldowns": dict(p.get("model_cooldowns") or {}),
            }
            for name, p in proxy.provider_stats.items()
        }
        self.addCleanup(self._restore)
        proxy.KEY_POOLS.clear()
        proxy._KEY_CURSORS.clear()
        for name in proxy.PROVIDERS:
            proxy.PROVIDER_ADAPTIVE_STATE[name] = {
                "current_interval_sec": None,
                "consecutive_successes": 0,
            }
            proxy.provider_stats[name] = {
                "total_requests": 0,
                "total_success": 0,
                "total_429": 0,
                "model_cooldowns": {},
            }

    def _restore(self) -> None:
        proxy.PROVIDER_ADAPTIVE_STATE.clear()
        proxy.PROVIDER_ADAPTIVE_STATE.update(self._state_snapshot)
        proxy.PROVIDER_MIN_INTERVAL_SEC.clear()
        proxy.PROVIDER_MIN_INTERVAL_SEC.update(self._provider_min_snapshot)
        proxy.KEY_POOLS.clear()
        proxy._KEY_CURSORS.clear()
        for name, snapshot in self._provider_stats_snapshot.items():
            proxy.provider_stats[name] = {
                "total_requests": snapshot["total_requests"],
                "total_success": snapshot["total_success"],
                "total_429": snapshot["total_429"],
                "model_cooldowns": dict(snapshot["model_cooldowns"]),
            }

    def test_provider_interval_env_parsing(self) -> None:
        with mock.patch.dict(
            os.environ,
            {
                "OPENROUTER_MIN_INTERVAL_SEC": "3.5",
                "GROQ_MIN_INTERVAL_SEC": "not-a-number",
            },
            clear=False,
        ):
            self.assertEqual(proxy._parse_float_env("OPENROUTER_MIN_INTERVAL_SEC"), 3.5)
            self.assertIsNone(proxy._parse_float_env("GROQ_MIN_INTERVAL_SEC"))
            self.assertIsNone(proxy._parse_float_env("TOKENROUTER_MISSING_INTERVAL_SEC"))

    def test_legacy_min_interval_fallback(self) -> None:
        with (
            mock.patch.dict(
                proxy.PROVIDER_MIN_INTERVAL_SEC,
                {"tokenrouter": None, "openrouter": None, "groq": None},
                clear=False,
            ),
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 15.0),
        ):
            for provider in ("tokenrouter", "openrouter", "groq"):
                self.assertEqual(proxy.provider_base_interval_sec(provider), 15.0)
                self.assertEqual(proxy.current_interval_sec(provider), 15.0)

    def test_per_provider_override_with_legacy_fallback(self) -> None:
        with (
            mock.patch.dict(
                proxy.PROVIDER_MIN_INTERVAL_SEC,
                {"tokenrouter": 15.0, "openrouter": 3.0, "groq": None},
                clear=False,
            ),
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 15.0),
        ):
            self.assertEqual(proxy.provider_base_interval_sec("tokenrouter"), 15.0)
            self.assertEqual(proxy.provider_base_interval_sec("openrouter"), 3.0)
            self.assertEqual(proxy.provider_base_interval_sec("groq"), 15.0)
            self.assertEqual(proxy.current_interval_sec("openrouter"), 3.0)

    def test_adaptive_increase_on_429_and_retry_after_ceiling(self) -> None:
        with (
            mock.patch.dict(
                proxy.PROVIDER_MIN_INTERVAL_SEC, {"openrouter": 3.0}, clear=False
            ),
            mock.patch.object(proxy, "ADAPTIVE_INCREASE_STEP_SEC", 2.0),
            mock.patch.object(proxy, "ADAPTIVE_MAX_INTERVAL_SEC", 10.0),
        ):
            self.assertEqual(proxy.current_interval_sec("openrouter"), 3.0)
            self.assertEqual(proxy.record_provider_rate_limit("openrouter"), 5.0)
            self.assertEqual(proxy.record_provider_rate_limit("openrouter", "4"), 7.0)
            # Numeric Retry-After larger than step wins, still bounded by ceiling.
            self.assertEqual(proxy.record_provider_rate_limit("openrouter", "9"), 9.0)
            self.assertEqual(proxy.record_provider_rate_limit("openrouter", "999"), 10.0)
            self.assertEqual(proxy.current_interval_sec("openrouter"), 10.0)

    def test_adaptive_decrease_after_success_streak_floor(self) -> None:
        with (
            mock.patch.dict(proxy.PROVIDER_MIN_INTERVAL_SEC, {"groq": 2.0}, clear=False),
            mock.patch.object(proxy, "ADAPTIVE_SUCCESS_STREAK", 2),
            mock.patch.object(proxy, "ADAPTIVE_DECREASE_FACTOR", 0.5),
            mock.patch.object(proxy, "ADAPTIVE_INCREASE_STEP_SEC", 2.0),
            mock.patch.object(proxy, "ADAPTIVE_MAX_INTERVAL_SEC", 20.0),
        ):
            self.assertEqual(proxy.record_provider_rate_limit("groq", "8"), 8.0)
            # First success only counts toward the streak; spacing is unchanged.
            self.assertEqual(proxy.record_provider_success("groq"), 8.0)
            self.assertEqual(proxy.current_interval_sec("groq"), 8.0)
            # Second consecutive success halves spacing toward the floor.
            self.assertEqual(proxy.record_provider_success("groq"), 4.0)
            self.assertEqual(proxy.current_interval_sec("groq"), 4.0)
            self.assertEqual(proxy.record_provider_success("groq"), 4.0)
            self.assertEqual(proxy.record_provider_success("groq"), 2.0)
            self.assertEqual(proxy.current_interval_sec("groq"), 2.0)
            # Repeated streaks never relax below the configured floor.
            self.assertEqual(proxy.record_provider_success("groq"), 2.0)
            self.assertEqual(proxy.record_provider_success("groq"), 2.0)
            self.assertEqual(proxy.current_interval_sec("groq"), 2.0)
            # 429 resets the success streak and tightens spacing again.
            self.assertEqual(proxy.record_provider_rate_limit("groq"), 4.0)
            self.assertEqual(proxy.record_provider_success("groq"), 4.0)
            self.assertEqual(proxy.record_provider_success("groq"), 2.0)

    def test_provider_spacing_is_isolated_across_providers(self) -> None:
        with (
            mock.patch.dict(
                proxy.PROVIDER_MIN_INTERVAL_SEC,
                {"tokenrouter": 15.0, "openrouter": 3.0, "groq": 2.0},
                clear=False,
            ),
            mock.patch.object(proxy, "ADAPTIVE_INCREASE_STEP_SEC", 5.0),
            mock.patch.object(proxy, "ADAPTIVE_MAX_INTERVAL_SEC", 60.0),
        ):
            self.assertEqual(proxy.record_provider_rate_limit("tokenrouter", "20"), 20.0)
            self.assertEqual(proxy.current_interval_sec("tokenrouter"), 20.0)
            self.assertEqual(proxy.current_interval_sec("openrouter"), 3.0)
            self.assertEqual(proxy.current_interval_sec("groq"), 2.0)

    def test_zero_base_disables_spacing_and_adaptation(self) -> None:
        with (
            mock.patch.dict(proxy.PROVIDER_MIN_INTERVAL_SEC, {"groq": 0.0}, clear=False),
            mock.patch.object(proxy, "ADAPTIVE_MAX_INTERVAL_SEC", 60.0),
        ):
            self.assertEqual(proxy.record_provider_rate_limit("groq", "30"), 0.0)
            self.assertEqual(proxy.current_interval_sec("groq"), 0.0)
            self.assertEqual(proxy.record_provider_success("groq"), 0.0)

    def test_request_spacing_uses_provider_interval_with_mocked_time_and_sleep(self) -> None:
        ok = httpx.Response(
            200,
            json={
                "id": "chatcmpl-adaptive",
                "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
            },
        )
        fake_time = mock.Mock()
        fake_time.monotonic.return_value = 1000.0
        sleep = mock.AsyncMock()

        async def scenario() -> None:
            with (
                mock.patch.dict(
                    proxy.PROVIDER_MIN_INTERVAL_SEC,
                    {"tokenrouter": 15.0, "openrouter": 3.0, "groq": 2.0},
                    clear=False,
                ),
                mock.patch.object(proxy, "time", fake_time),
                mock.patch.object(proxy, "ENFORCE_FREE_ONLY", True),
                mock.patch.object(proxy, "ADAPTIVE_SUCCESS_STREAK", 3),
                mock.patch.object(
                    proxy.client, "request", new=mock.AsyncMock(return_value=ok)
                ),
                mock.patch.object(proxy.asyncio, "sleep", new=sleep),
            ):
                req = _StreamRequest(stream=False)
                first = await proxy._forward_to_provider(
                    "openrouter", "chat/completions", req
                )
                self.assertEqual(first.status_code, 200)
                sleep.assert_not_awaited()
                second = await proxy._forward_to_provider(
                    "openrouter", "chat/completions", req
                )
                self.assertEqual(second.status_code, 200)
                sleep.assert_awaited_once_with(3.0)

        asyncio.run(scenario())

    def test_request_429_increases_only_that_provider_interval(self) -> None:
        upstream_429 = httpx.Response(
            429,
            headers={"retry-after": "4"},
            json={"error": {"message": "rate limited"}},
        )
        fake_time = mock.Mock()
        fake_time.monotonic.return_value = 5000.0

        async def scenario() -> None:
            with (
                mock.patch.dict(
                    proxy.PROVIDER_MIN_INTERVAL_SEC,
                    {"tokenrouter": 2.0, "openrouter": 1.0, "groq": 1.0},
                    clear=False,
                ),
                mock.patch.object(proxy, "time", fake_time),
                mock.patch.object(proxy, "MAX_ATTEMPTS", 1),
                mock.patch.object(proxy, "ENFORCE_FREE_ONLY", True),
                mock.patch.object(proxy, "ADAPTIVE_INCREASE_STEP_SEC", 2.0),
                mock.patch.object(proxy, "ADAPTIVE_MAX_INTERVAL_SEC", 10.0),
                mock.patch.object(
                    proxy.client,
                    "request",
                    new=mock.AsyncMock(return_value=upstream_429),
                ),
                mock.patch.object(proxy.asyncio, "sleep", new=mock.AsyncMock()),
            ):
                resp = await proxy._forward_to_provider(
                    "tokenrouter", "chat/completions", _StreamRequest(stream=False)
                )
                self.assertEqual(resp.status_code, 503)
                self.assertEqual(proxy.current_interval_sec("tokenrouter"), 4.0)
                self.assertEqual(proxy.current_interval_sec("openrouter"), 1.0)
                self.assertEqual(proxy.current_interval_sec("groq"), 1.0)

        asyncio.run(scenario())

    def test_health_exposes_effective_intervals_and_keeps_legacy_fields(self) -> None:
        with (
            mock.patch.dict(
                proxy.PROVIDER_MIN_INTERVAL_SEC,
                {"tokenrouter": 15.0, "openrouter": 3.0, "groq": 2.0},
                clear=False,
            ),
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 15.0),
            mock.patch.object(proxy, "ADAPTIVE_INCREASE_STEP_SEC", 2.0),
            mock.patch.object(proxy, "ADAPTIVE_MAX_INTERVAL_SEC", 60.0),
        ):
            proxy.record_provider_rate_limit("groq", "5")
            health = self.client.get("/health").json()
        self.assertEqual(health["min_interval_sec"], 15.0)
        self.assertEqual(
            health["provider_min_interval_sec"],
            {"tokenrouter": 15.0, "openrouter": 3.0, "groq": 2.0},
        )
        self.assertEqual(
            health["provider_current_interval_sec"],
            {"tokenrouter": 15.0, "openrouter": 3.0, "groq": 5.0},
        )
        tr = health["providers"]["tokenrouter"]
        self.assertEqual(tr["min_interval_sec"], 15.0)
        self.assertEqual(tr["current_interval_sec"], 15.0)
        self.assertEqual(tr["max_interval_sec"], 60.0)
        self.assertEqual(tr["consecutive_successes"], 0)
        self.assertEqual(health["providers"]["openrouter"]["current_interval_sec"], 3.0)
        self.assertEqual(health["providers"]["groq"]["current_interval_sec"], 5.0)
        for field in (
            "configured",
            "key_count",
            "keys",
            "upstream",
            "fail_fast_429",
            "cooldown_remaining_sec",
            "model_cooldowns",
            "total_requests",
            "total_success",
            "total_429",
        ):
            self.assertIn(field, tr)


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

    def test_single_key_acquire_honors_cooldown(self) -> None:
        pcfg = {"api_key": "k1"}

        async def scenario() -> None:
            with mock.patch.object(proxy, "MAX_WAIT_SEC", 10.0):
                st = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertIsNotNone(st)
                st["cooldown_until"] = time.monotonic() + 5
                sleep = mock.AsyncMock()
                with mock.patch.object(proxy.asyncio, "sleep", new=sleep):
                    waited = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertIs(waited, st)
                sleep.assert_awaited_once()
                self.assertAlmostEqual(sleep.await_args.args[0], 5.0, delta=0.5)
                self.assertLessEqual(st["cooldown_until"], time.monotonic())

                # Cooling longer than MAX_WAIT_SEC returns deterministically
                # without sleeping or handing back the cooling key.
                st["cooldown_until"] = time.monotonic() + 60
                sleep2 = mock.AsyncMock()
                with mock.patch.object(proxy.asyncio, "sleep", new=sleep2):
                    blocked = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertIsNone(blocked)
                sleep2.assert_not_awaited()

        asyncio.run(scenario())

    def test_all_keys_cooling_waits_for_earliest_or_returns_none(self) -> None:
        pcfg = {"api_key": "k1"}

        async def scenario() -> None:
            with (
                mock.patch.dict(os.environ, {"TOKENROUTER_API_KEY_2": "k2"}, clear=False),
                mock.patch.object(proxy, "MAX_WAIT_SEC", 10.0),
            ):
                first = await proxy.acquire_key_state("tokenrouter", pcfg)
                second = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertEqual(first["key"], "k1")
                self.assertEqual(second["key"], "k2")

                now = time.monotonic()
                first["cooldown_until"] = now + 4
                second["cooldown_until"] = now + 8
                sleep = mock.AsyncMock()
                with mock.patch.object(proxy.asyncio, "sleep", new=sleep):
                    picked = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertIs(picked, first)
                sleep.assert_awaited_once()
                self.assertAlmostEqual(sleep.await_args.args[0], 4.0, delta=0.5)

                # Both cooling beyond MAX_WAIT_SEC -> deterministic None, never
                # a cooling key after the sleep cap.
                now = time.monotonic()
                first["cooldown_until"] = now + 60
                second["cooldown_until"] = now + 70
                sleep2 = mock.AsyncMock()
                with mock.patch.object(proxy.asyncio, "sleep", new=sleep2):
                    blocked = await proxy.acquire_key_state("tokenrouter", pcfg)
                self.assertIsNone(blocked)
                sleep2.assert_not_awaited()

        asyncio.run(scenario())

    def test_health_reports_key_cooldown_and_in_flight(self) -> None:
        async def scenario() -> None:
            st = await proxy.acquire_key_state(
                "tokenrouter", proxy.PROVIDERS["tokenrouter"]
            )
            self.assertIsNotNone(st)
            await st["lock"].acquire()
            st["cooldown_until"] = time.monotonic() + 45
            try:
                health = json.loads((await proxy.health()).body)
                tr = health["providers"]["tokenrouter"]
                self.assertEqual(tr["key_count"], 1)
                key_health = tr["keys"][0]
                self.assertTrue(key_health["in_flight"])
                self.assertGreater(key_health["cooldown_remaining_sec"], 0)
            finally:
                st["lock"].release()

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


@unittest.skipIf(proxy is None, f"proxy dependencies unavailable: {PROXY_IMPORT_ERROR}")
class TestProxyStreamingKeyLease(unittest.TestCase):
    def setUp(self) -> None:
        self._stats_snapshot = dict(proxy.stats)
        self.addCleanup(self._restore_stats)
        self._provider_stats_snapshot = {
            name: {
                "total_requests": p["total_requests"],
                "total_success": p["total_success"],
                "total_429": p["total_429"],
                "model_cooldowns": dict(p.get("model_cooldowns") or {}),
            }
            for name, p in proxy.provider_stats.items()
        }
        self.addCleanup(self._restore_provider_stats)
        self._orig_tokenrouter_key = proxy.PROVIDERS["tokenrouter"]["api_key"]
        proxy.PROVIDERS["tokenrouter"]["api_key"] = "lease-test-key"
        self.addCleanup(
            proxy.PROVIDERS["tokenrouter"].__setitem__,
            "api_key",
            self._orig_tokenrouter_key,
        )
        pool_env = {f"TOKENROUTER_API_KEY_{i}": "" for i in range(2, 21)}
        pool_env["TOKENROUTER_API_KEYS"] = ""
        self._patches = [
            mock.patch.object(proxy, "MIN_INTERVAL_SEC", 0.0),
            mock.patch.dict(os.environ, pool_env, clear=False),
        ]
        for patcher in self._patches:
            patcher.start()
            self.addCleanup(patcher.stop)
        proxy.KEY_POOLS.clear()
        proxy._KEY_CURSORS.clear()
        self.addCleanup(proxy.KEY_POOLS.pop, "tokenrouter", None)
        proxy.stats["in_flight"] = 0
        proxy.stats["queued"] = 0

    def _restore_stats(self) -> None:
        proxy.stats.clear()
        proxy.stats.update(self._stats_snapshot)

    def _restore_provider_stats(self) -> None:
        for name, snapshot in self._provider_stats_snapshot.items():
            proxy.provider_stats[name] = {
                "total_requests": snapshot["total_requests"],
                "total_success": snapshot["total_success"],
                "total_429": snapshot["total_429"],
                "model_cooldowns": dict(snapshot["model_cooldowns"]),
            }

    def test_streaming_holds_key_lease_until_body_finishes(self) -> None:
        async def scenario() -> None:
            first = _GatedStreamResponse(
                200,
                [b'data: {"choices":[]}\n\n', b"data: [DONE]\n\n"],
                {"content-type": "text/event-stream"},
            )
            second = _FakeStreamResponse(
                200,
                [b"data: [DONE]\n\n"],
                {"content-type": "text/event-stream"},
            )
            sent: list[object] = []

            async def fake_send(req, stream=False):
                resp = first if not sent else second
                sent.append(resp)
                return resp

            with (
                mock.patch.object(
                    proxy.client, "build_request", return_value=object()
                ) as build_request,
                mock.patch.object(proxy.client, "send", new=fake_send),
            ):
                resp = await proxy._forward_to_provider(
                    "tokenrouter", "chat/completions", _StreamRequest(stream=True)
                )
                body_iter = resp.body_iterator
                self.assertIn(b"choices", await body_iter.__anext__())

                # While the first stream is paused mid-body the single key's
                # lease is still held and /health reports it in-flight.
                self.assertEqual(proxy.stats["in_flight"], 1)
                health = json.loads((await proxy.health()).body)
                self.assertEqual(health["in_flight"], 1)
                keys_health = health["providers"]["tokenrouter"]["keys"]
                self.assertEqual(len(keys_health), 1)
                self.assertTrue(keys_health[0]["in_flight"])

                # A second request for the same single key must wait rather
                # than reaching upstream while the first stream is active.
                second_task = asyncio.create_task(
                    proxy._forward_to_provider(
                        "tokenrouter", "chat/completions", _StreamRequest(stream=True)
                    )
                )
                try:
                    await asyncio.sleep(0)
                    await asyncio.sleep(0)
                    self.assertFalse(second_task.done())
                    self.assertEqual(len(sent), 1)
                    self.assertEqual(build_request.call_count, 1)
                    self.assertEqual(proxy.stats["queued"], 1)
                    queued_health = json.loads((await proxy.health()).body)
                    self.assertEqual(queued_health["in_flight"], 1)
                    self.assertEqual(queued_health["queued"], 1)

                    # Completing the first body releases the lease exactly
                    # once and lets the queued second request start.
                    first.gate.set()
                    rest = [chunk async for chunk in body_iter]
                    self.assertEqual(rest, [b"data: [DONE]\n\n"])
                    self.assertEqual(proxy.stats["in_flight"], 0)
                    self.assertFalse(
                        proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
                    )
                    released_health = json.loads((await proxy.health()).body)
                    self.assertEqual(released_health["in_flight"], 0)
                    self.assertFalse(
                        released_health["providers"]["tokenrouter"]["keys"][0]["in_flight"]
                    )

                    resp2 = await second_task
                finally:
                    if not second_task.done():
                        second_task.cancel()
                        with contextlib.suppress(asyncio.CancelledError):
                            await second_task

                self.assertEqual(len(sent), 2)
                self.assertEqual(build_request.call_count, 2)
                self.assertEqual(proxy.stats["in_flight"], 1)
                drained = [chunk async for chunk in resp2.body_iterator]
                self.assertEqual(drained, [b"data: [DONE]\n\n"])
                self.assertEqual(proxy.stats["in_flight"], 0)
                self.assertFalse(
                    proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
                )
                final_health = json.loads((await proxy.health()).body)
                self.assertEqual(final_health["in_flight"], 0)
                self.assertFalse(
                    final_health["providers"]["tokenrouter"]["keys"][0]["in_flight"]
                )

        asyncio.run(scenario())

    def test_streaming_releases_key_lease_on_upstream_error(self) -> None:
        async def scenario() -> None:
            fake = _FailingStreamResponse(
                200,
                [b'data: {"choices":[]}\n\n'],
                httpx.ReadError("upstream stream broke"),
                {"content-type": "text/event-stream"},
            )

            async def fake_send(req, stream=False):
                return fake

            with (
                mock.patch.object(proxy.client, "build_request", return_value=object()),
                mock.patch.object(proxy.client, "send", new=fake_send),
            ):
                resp = await proxy._forward_to_provider(
                    "tokenrouter", "chat/completions", _StreamRequest(stream=True)
                )
                body_iter = resp.body_iterator
                self.assertIn(b"choices", await body_iter.__anext__())
                self.assertEqual(proxy.stats["in_flight"], 1)
                with self.assertRaises(httpx.ReadError):
                    await body_iter.__anext__()

            self.assertTrue(fake.closed)
            self.assertEqual(proxy.stats["in_flight"], 0)
            self.assertFalse(
                proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
            )
            health = json.loads((await proxy.health()).body)
            self.assertEqual(health["in_flight"], 0)
            self.assertFalse(health["providers"]["tokenrouter"]["keys"][0]["in_flight"])

        asyncio.run(scenario())

    def test_streaming_releases_key_lease_on_cancellation(self) -> None:
        async def scenario() -> None:
            fake = _GatedStreamResponse(
                200,
                [b'data: {"choices":[]}\n\n', b"data: [DONE]\n\n"],
                {"content-type": "text/event-stream"},
            )

            async def fake_send(req, stream=False):
                return fake

            with (
                mock.patch.object(proxy.client, "build_request", return_value=object()),
                mock.patch.object(proxy.client, "send", new=fake_send),
            ):
                resp = await proxy._forward_to_provider(
                    "tokenrouter", "chat/completions", _StreamRequest(stream=True)
                )
                body_iter = resp.body_iterator
                self.assertIn(b"choices", await body_iter.__anext__())
                self.assertEqual(proxy.stats["in_flight"], 1)

                async def consume() -> None:
                    async for _ in body_iter:
                        pass

                consumer = asyncio.create_task(consume())
                await asyncio.sleep(0)
                await asyncio.sleep(0)
                self.assertFalse(consumer.done())
                self.assertEqual(proxy.stats["in_flight"], 1)

                consumer.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await consumer

            self.assertTrue(fake.closed)
            self.assertEqual(proxy.stats["in_flight"], 0)
            self.assertFalse(
                proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
            )
            health = json.loads((await proxy.health()).body)
            self.assertEqual(health["in_flight"], 0)
            self.assertFalse(health["providers"]["tokenrouter"]["keys"][0]["in_flight"])

        asyncio.run(scenario())


    def test_streaming_aborted_before_first_body_chunk_releases_lease(self) -> None:
        async def scenario() -> None:
            first = _GatedStreamResponse(
                200,
                [b'data: {"choices":[]}\n\n', b"data: [DONE]\n\n"],
                {"content-type": "text/event-stream"},
            )
            second = _FakeStreamResponse(
                200,
                [b"data: [DONE]\n\n"],
                {"content-type": "text/event-stream"},
            )
            sent: list[object] = []

            async def fake_send(req, stream=False):
                resp = first if not sent else second
                sent.append(resp)
                return resp

            async def receive():
                await asyncio.sleep(3600)
                return {"type": "http.disconnect"}

            async def aborting_send(message):
                raise OSError("client disconnected before first chunk")

            with (
                mock.patch.object(proxy.client, "build_request", return_value=object()),
                mock.patch.object(proxy.client, "send", new=fake_send),
                mock.patch.object(
                    proxy, "record_usage", wraps=proxy.record_usage
                ) as record,
            ):
                resp = await proxy._forward_to_provider(
                    "tokenrouter", "chat/completions", _StreamRequest(stream=True)
                )
                self.assertEqual(proxy.stats["in_flight"], 1)
                self.assertTrue(
                    proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
                )

                # ASGI client goes away before the first body chunk is pulled
                # (send fails while delivering http.response.start).
                with self.assertRaises(Exception):
                    await resp(
                        {"type": "http", "asgi": {"spec_version": "2.4"}},
                        receive,
                        aborting_send,
                    )

                # Cleanup ran exactly once even though the body generator was
                # never entered.
                self.assertTrue(first.closed)
                self.assertEqual(proxy.stats["in_flight"], 0)
                self.assertEqual(record.call_count, 1)
                self.assertFalse(
                    proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
                )
                health = json.loads((await proxy.health()).body)
                self.assertEqual(health["in_flight"], 0)
                self.assertFalse(
                    health["providers"]["tokenrouter"]["keys"][0]["in_flight"]
                )

                # Repeated close is idempotent (no double release / underflow).
                await resp.aclose()
                self.assertEqual(proxy.stats["in_flight"], 0)
                self.assertEqual(record.call_count, 1)

                # A subsequent request for the same single key proceeds.
                resp2 = await proxy._forward_to_provider(
                    "tokenrouter", "chat/completions", _StreamRequest(stream=True)
                )
                drained = [chunk async for chunk in resp2.body_iterator]
                self.assertEqual(drained, [b"data: [DONE]\n\n"])
                self.assertEqual(len(sent), 2)
                self.assertEqual(proxy.stats["in_flight"], 0)
                self.assertFalse(
                    proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
                )

        asyncio.run(scenario())

    def test_streaming_closed_unstarted_body_iterator_releases_lease(self) -> None:
        async def scenario() -> None:
            fake = _GatedStreamResponse(
                200,
                [b'data: {"choices":[]}\n\n', b"data: [DONE]\n\n"],
                {"content-type": "text/event-stream"},
            )

            async def fake_send(req, stream=False):
                return fake

            with (
                mock.patch.object(proxy.client, "build_request", return_value=object()),
                mock.patch.object(proxy.client, "send", new=fake_send),
            ):
                resp = await proxy._forward_to_provider(
                    "tokenrouter", "chat/completions", _StreamRequest(stream=True)
                )
                self.assertEqual(proxy.stats["in_flight"], 1)
                self.assertTrue(
                    proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
                )

                # Close the body iterator without ever pulling a chunk.
                await resp.body_iterator.aclose()

            self.assertTrue(fake.closed)
            self.assertEqual(proxy.stats["in_flight"], 0)
            self.assertFalse(
                proxy.KEY_POOLS["tokenrouter"]["lease-test-key"]["lock"].locked()
            )
            health = json.loads((await proxy.health()).body)
            self.assertEqual(health["in_flight"], 0)
            self.assertFalse(health["providers"]["tokenrouter"]["keys"][0]["in_flight"])

        asyncio.run(scenario())


if __name__ == "__main__":
    unittest.main()
