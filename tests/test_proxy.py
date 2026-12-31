from __future__ import annotations

import json
import os
import pathlib
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
os.environ.setdefault("TOKENROUTER_API_KEY", "test-key")

try:
    import proxy  # noqa: E402
except (ImportError, RuntimeError) as exc:  # optional server deps may be absent
    proxy = None  # type: ignore[assignment]
    PROXY_IMPORT_ERROR: Exception | None = exc
else:
    PROXY_IMPORT_ERROR = None


@unittest.skipIf(proxy is None, f"proxy dependencies unavailable: {PROXY_IMPORT_ERROR}")
class TestProxyHelpers(unittest.TestCase):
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


if __name__ == "__main__":
    unittest.main()
