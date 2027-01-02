"""Lightweight documentation/configuration consistency checks.

These tests parse the example configs and compare them with the documented
schema/defaults so documentation drift is caught without any network, git, or
LLM access.
"""
from __future__ import annotations

import json
import pathlib
import re
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent


def _read(rel: str) -> str:
    return (ROOT / rel).read_text(encoding="utf-8")


def _parse_env_example(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if "=" not in line:
            raise AssertionError(f"invalid .env.example line: {raw!r}")
        key, value = line.split("=", 1)
        key = key.strip()
        if not re.fullmatch(r"[A-Z][A-Z0-9_]*", key):
            raise AssertionError(f"invalid env key: {key!r}")
        if key in values:
            raise AssertionError(f"duplicate env key: {key}")
        values[key] = value.strip()
    return values


def _config_table_rows() -> dict[str, list[str]]:
    text = _read("docs/CONFIGURATION.md")
    rows: dict[str, list[str]] = {}
    for line in text.splitlines():
        if not line.startswith("| `"):
            continue
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if len(cells) < 4:
            continue
        for name in re.findall(r"`([A-Za-z0-9_]+)`", cells[0]):
            rows.setdefault(name, cells)
    return rows


class TestDocsConfigConsistency(unittest.TestCase):
    def test_env_example_parses_and_includes_batch_keys(self) -> None:
        text = _read(".env.example")
        env = _parse_env_example(text)
        self.assertEqual(env["PROXY_PORT"], "47821")
        for key in (
            "TOKENROUTER_API_KEY",
            "TOKENROUTER_MIN_INTERVAL_SEC",
            "OPENROUTER_MIN_INTERVAL_SEC",
            "GROQ_MIN_INTERVAL_SEC",
            "MIN_INTERVAL_SEC",
            "ADAPTIVE_SUCCESS_STREAK",
            "ADAPTIVE_DECREASE_FACTOR",
            "ADAPTIVE_INCREASE_STEP_SEC",
            "ADAPTIVE_MAX_INTERVAL_SEC",
            "MAX_ATTEMPTS",
            "PROVIDER_COOLDOWN_SEC",
            "ENFORCE_FREE_ONLY",
        ):
            self.assertIn(key, env)
        self.assertEqual(env["PROVIDER_COOLDOWN_SEC"], "15.0")
        self.assertEqual(env["MIN_INTERVAL_SEC"], "15.0")
        self.assertEqual(env["TOKENROUTER_MIN_INTERVAL_SEC"], "15.0")
        self.assertEqual(env["OPENROUTER_MIN_INTERVAL_SEC"], "3.0")
        self.assertEqual(env["GROQ_MIN_INTERVAL_SEC"], "2.0")
        # Key-pool config must be discoverable for every provider.
        for token in ("TOKENROUTER_API_KEYS", "OPENROUTER_API_KEYS", "GROQ_API_KEYS"):
            self.assertIn(token, text)

    def test_configuration_env_example_column_matches_env_example(self) -> None:
        env = _parse_env_example(_read(".env.example"))
        rows = _config_table_rows()
        checked = 0
        for key, value in env.items():
            row = rows.get(key)
            if not row or "`proxy.py`" not in row[1]:
                continue
            self.assertIn(
                value,
                row[3],
                f"CONFIGURATION.md .env.example column for {key} does not include {value!r}",
            )
            checked += 1
        self.assertGreaterEqual(checked, 10)

        provider_mins = rows["TOKENROUTER_MIN_INTERVAL_SEC"]
        for value in ("15.0", "3.0", "2.0"):
            self.assertIn(value, provider_mins[3])
        self.assertIn("2.0", provider_mins[2])

        cfg = _read("docs/CONFIGURATION.md")
        self.assertIn("Code defaults vs example tuning", cfg)
        self.assertIn("Defaults vs `projects.example.json`", cfg)
        self.assertIn("`15.0`", rows["PROVIDER_COOLDOWN_SEC"][3])
        self.assertIn("`300.0`", rows["PROVIDER_COOLDOWN_SEC"][2])

    def test_projects_example_valid_schema_and_documented(self) -> None:
        data = json.loads(_read("projects.example.json"))
        self.assertIsInstance(data, dict)
        self.assertIsInstance(data["primary_model"], str)
        self.assertTrue(data["primary_model"])
        self.assertIsInstance(data["fallback_models"], list)
        self.assertIsInstance(data["architecture_tier_models"], list)
        self.assertIsInstance(data["projects"], list)
        self.assertTrue(data["projects"])

        cfg = _read("docs/CONFIGURATION.md")
        for key in data:
            self.assertIn(f"`{key}`", cfg, f"project example key {key!r} is undocumented")
        for project in data["projects"]:
            for key in ("name", "path", "branch", "enabled", "test_cmd"):
                self.assertIn(key, project)
            self.assertIsInstance(project["name"], str)
            self.assertIsInstance(project["path"], str)
            self.assertIsInstance(project["branch"], str)
            self.assertIsInstance(project["enabled"], bool)
            self.assertIsInstance(project["test_cmd"], str)

        self.assertEqual(data["git_guard_timeout_sec"], 600)
        self.assertEqual(data["push_retry_max_attempts"], 3)
        self.assertEqual(data["push_retry_backoff_sec"], 30)
        self.assertEqual(data["push_retry_max_backoff_sec"], 900)
        self.assertEqual(data["quota_cooldown_sec"], 3600)
        self.assertEqual(data["pause_on_battery"], False)
        self.assertEqual(data["pause_on_battery_pct"], 20)
        self.assertEqual(data["coder_timeout_sec"], 900)
        self.assertEqual(data["reviewer_timeout_sec"], 300)
        self.assertEqual(data["orchestrator_timeout_sec"], 300)

        rows = _config_table_rows()
        self.assertEqual(rows["fallback_cooldown_sec"][2], "`300`")
        self.assertEqual(rows["max_opencode_free_calls_per_day"][2], "`30`")
        self.assertEqual(rows["git_guard_timeout_sec"][2], "`600`")
        self.assertEqual(rows["pause_on_battery"][2], "`false`")
        self.assertEqual(rows["pause_on_battery_pct"][2], "`20`")
        self.assertEqual(rows["early_abort_rate_limit_hits"][2], "`3`")
        # Example tuning intentionally differs from the code defaults.
        self.assertEqual(data["fallback_cooldown_sec"], 120)
        self.assertEqual(data["max_opencode_free_calls_per_day"], 60)
        self.assertEqual(data["rate_limit_retries"], 2)
        self.assertEqual(data["rate_limit_wait_max_sec"], 300)

    def test_no_contradictory_global_lock_or_pool_claims(self) -> None:
        for rel in (
            "README.md",
            "docs/ARCHITECTURE.md",
            "docs/CONFIGURATION.md",
            "docs/USAGE.md",
            "docs/limitations.md",
        ):
            text = _read(rel)
            self.assertNotIn("global `asyncio.Lock`", text, rel)
            self.assertNotIn("serialized asyncio.Lock + retry", text, rel)

        architecture = _read("docs/ARCHITECTURE.md")
        for token in ("LeasedStreamingResponse", "KEY_POOLS", "adaptive", "queue_lock"):
            self.assertIn(token, architecture)

        limitations = _read("docs/limitations.md")
        self.assertIn("OPENROUTER_", limitations)
        self.assertIn("GROQ_", limitations)

        readme = _read("README.md")
        self.assertIn("`max_opencode_free_calls_per_day` (default `30`)", readme)
        self.assertIn("adaptive spacing", readme)
        for name in ("proxy.log", "watchdog.log", "runner.log"):
            self.assertIn(name, readme)


if __name__ == "__main__":
    unittest.main()
