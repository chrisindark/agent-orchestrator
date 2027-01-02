from __future__ import annotations

import json
import io
import os
import pathlib
import re
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stdout
from unittest import mock
from typing import Any

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import runner  # noqa: E402


def _init_repo(path: pathlib.Path, branch: str = "staging") -> None:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", branch], cwd=path, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=path, check=True)
    subprocess.run(["git", "config", "user.name", "Test"], cwd=path, check=True)
    (path / "base.txt").write_text("v1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=path, check=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=path, check=True, capture_output=True)


class TestRunnerHelpers(unittest.TestCase):
    def test_slugify_task_id(self) -> None:
        self.assertEqual(runner.slugify_task_id("Add /api/health route!"), "add-api-health-route")
        self.assertEqual(runner.slugify_task_id("   "), "task")

    def test_extract_json_object_variants(self) -> None:
        self.assertEqual(
            runner.extract_json_object('{"action":"NONE","reason":"idle"}'),
            {"action": "NONE", "reason": "idle"},
        )
        fenced = 'Sure!\n```json\n{"verdict":"APPROVED","commit_message":"ok"}\n```'
        self.assertEqual(runner.extract_json_object(fenced)["verdict"], "APPROVED")
        raw_nl = 'Pre\n{"action":"TASK","task_id":"nl","instructions":"line 1\nline 2","verdict":"APPROVED"}\nPost'
        parsed = runner.extract_json_object(raw_nl)
        self.assertEqual(parsed["task_id"], "nl")
        self.assertEqual(parsed["instructions"], "line 1\nline 2")
        self.assertIsNone(runner.extract_json_object("no json here"))

    def test_clamp_commit_header(self) -> None:
        long_hdr = (
            "fix(api): treat VERCEL=yes as production in migration scripts and "
            "add Docker/Vercel/Render/Railway deploy runbook"
        )
        clamped = runner.clamp_commit_header(long_hdr, 72)
        self.assertLessEqual(len(clamped), 72)
        self.assertTrue(clamped.startswith("fix(api): treat VERCEL=yes"))

        self.assertEqual(
            runner.clamp_commit_header("feat(api): add live health check.", 72),
            "feat(api): add live health check",
        )
        with_body = f"{long_hdr}\n\nExtra context line."
        res = runner.clamp_commit_header(with_body, 72)
        lines = res.splitlines()
        self.assertLessEqual(len(lines[0]), 72)
        self.assertIn("Extra context line.", res)

    def test_slugify_task_id_preserves_underscore_and_truncates(self) -> None:
        self.assertEqual(runner.slugify_task_id("foo_bar  baz"), "foo_bar-baz")
        self.assertEqual(runner.slugify_task_id("a" * 60), "a" * 48)
        self.assertEqual(runner.slugify_task_id("---"), "task")

    def test_git_guard_output_helpers(self) -> None:
        ansi = "\x1b[31mruff-format\x1b[0m would reformat\n\x1b[1mFAILED\x1b[0m"
        self.assertEqual(runner.strip_ansi(ansi), "ruff-format would reformat\nFAILED")
        formatted = runner.format_git_guard_output(ansi + "\n" + "a" * 2000, limit=100)
        self.assertNotIn("\x1b", formatted)
        self.assertIn("ruff-format", formatted)
        self.assertLessEqual(len(formatted), 100)
        self.assertTrue(formatted.endswith("... (truncated)"))
        self.assertEqual(runner.classify_git_guard_failure(ansi), "hook_failure")
        self.assertEqual(
            runner.classify_git_guard_failure("REFUSING COMMIT: sensitive or local-tool files"),
            "hard_refusal",
        )
        self.assertEqual(
            runner.classify_git_guard_failure("[git-guard] REFUSING PUSH: no 'origin' remote"),
            "hard_refusal",
        )
        self.assertEqual(
            runner.resolve_git_guard_timeout(
                {"git_guard_timeout_sec": 12}, {"git_guard_timeout_sec": 34}, {"git_guard_timeout_sec": 56}
            ),
            12,
        )
        self.assertEqual(runner.resolve_git_guard_timeout({}, {}, {}), runner.GIT_GUARD_DEFAULT_TIMEOUT_SEC)
        self.assertEqual(runner.resolve_git_guard_timeout({}, {"git_guard_timeout_sec": 0}, {}), 1)

    def test_normalize_task_string_shorthand_and_defaults(self) -> None:
        proj = {"name": "demo", "branch": "develop", "test_cmd": "make test"}
        nt = runner.normalize_task("  Add /api/health route!  ", proj)
        self.assertEqual(nt["task_id"], "add-api-health-route")
        self.assertEqual(nt["title"], "Add /api/health route!")
        self.assertEqual(nt["instructions"], "Add /api/health route!")
        self.assertEqual(nt["acceptance_criteria"], [])
        self.assertEqual(nt["files_to_check"], [])
        self.assertEqual(nt["depends_on"], [])
        self.assertEqual(nt["test_cmd"], "make test")
        self.assertEqual(nt["branch"], "")
        self.assertEqual(nt["base_branch"], "develop")
        self.assertEqual(nt["status"], "pending")

        defaulted = runner.normalize_task("Plain task", {"name": "demo"})
        self.assertEqual(defaulted["base_branch"], "staging")
        self.assertEqual(defaulted["test_cmd"], "")

    def test_normalize_task_dict_defaults_and_optional_branches(self) -> None:
        proj = {"name": "demo", "test_cmd": "pytest"}
        minimal = runner.normalize_task({"title": "Tidy docs"}, proj)
        self.assertEqual(minimal["task_id"], "tidy-docs")
        self.assertEqual(minimal["instructions"], "Tidy docs")
        self.assertEqual(minimal["test_cmd"], "pytest")
        self.assertEqual(minimal["branch"], "")
        self.assertEqual(minimal["base_branch"], "staging")
        self.assertEqual(minimal["status"], "pending")

        untitled = runner.normalize_task({}, proj)
        self.assertEqual(untitled["task_id"], "task")
        self.assertEqual(untitled["title"], "task")
        self.assertEqual(untitled["instructions"], "task")

        with_branches = runner.normalize_task(
            {
                "task_id": "branch-task",
                "title": "Branch task",
                "branch": " feature/x ",
                "base_branch": " staging ",
            },
            {"name": "demo", "branch": "main", "test_cmd": "pytest"},
        )
        self.assertEqual(with_branches["branch"], "feature/x")
        self.assertEqual(with_branches["base_branch"], "staging")

        overrides = runner.normalize_task(
            {
                "title": "Custom",
                "test_cmd": "  npm test  ",
                "open_pr": True,
                "ci_timeout_sec": 0,
                "max_files_changed": 3,
            },
            proj,
        )
        self.assertEqual(overrides["test_cmd"], "npm test")
        self.assertTrue(overrides["open_pr"])
        self.assertEqual(overrides["ci_timeout_sec"], 0)
        self.assertEqual(overrides["max_files_changed"], 3)
        self.assertNotIn("wait_for_ci", overrides)

    def test_normalize_task_tier_mapping(self) -> None:
        proj = {"name": "demo"}
        cases = [
            ("architecture", "architecture"),
            ("REFactor", "architecture"),
            ("arch", "architecture"),
            ("small", "small"),
            ("Trivial", "small"),
            ("weird", ""),
            ("", ""),
            (None, ""),
        ]
        for raw, expected in cases:
            nt = runner.normalize_task({"title": "T", "tier": raw}, proj)
            self.assertEqual(nt["tier"], expected, raw)
        self.assertEqual(runner.normalize_task("Plain task", proj)["tier"], "")

    def test_is_queue_only_defaults_and_precedence(self) -> None:
        self.assertTrue(runner.is_queue_only({}, {}))
        self.assertTrue(runner.is_queue_only({}, {"queue_only": True}))
        self.assertFalse(runner.is_queue_only({}, {"queue_only": False}))
        self.assertTrue(runner.is_queue_only({"queue_only": True}, {"queue_only": False}))
        self.assertFalse(runner.is_queue_only({"queue_only": False}, {"queue_only": True}))
        self.assertFalse(runner.is_queue_only({"queue_only": 0}, {"queue_only": True}))

    def test_extract_json_object_fenced_embedded_and_invalid(self) -> None:
        self.assertEqual(
            runner.extract_json_object('{"verdict":"APPROVED","issues":[]}'),
            {"verdict": "APPROVED", "issues": []},
        )
        raw_nl = '{"verdict":"APPROVED","instructions":"line 1\nline 2"}'
        self.assertEqual(runner.extract_json_object(raw_nl)["instructions"], "line 1\nline 2")
        self.assertEqual(
            runner.extract_json_object('```\n{"verdict":"APPROVED"}\n```'),
            {"verdict": "APPROVED"},
        )
        fenced_nl = (
            '```json\n{"action":"TASK","instructions":"line 1\nline 2",'
            '"verdict":"APPROVED"}\n```'
        )
        self.assertEqual(runner.extract_json_object(fenced_nl)["instructions"], "line 1\nline 2")
        embedded = (
            'Result follows: {"action":"TASK","task_id":"x","verdict":"APPROVED"} '
            "trailing words"
        )
        self.assertEqual(
            runner.extract_json_object(embedded),
            {"action": "TASK", "task_id": "x", "verdict": "APPROVED"},
        )
        self.assertEqual(
            runner.extract_json_object('prefix {"verdict":"APPROVED","issues":[]} suffix'),
            {"verdict": "APPROVED", "issues": []},
        )
        self.assertIsNone(runner.extract_json_object(""))
        self.assertIsNone(runner.extract_json_object('["not", "an", "object"]'))
        self.assertIsNone(runner.extract_json_object('{"no": "action key"} trailing'))
        self.assertIsNone(runner.extract_json_object('```json\n{"action": broken}\n```'))

    def test_clamp_commit_header_edge_cases(self) -> None:
        self.assertEqual(runner.clamp_commit_header(""), "")
        self.assertEqual(runner.clamp_commit_header("   \n  "), "")
        self.assertEqual(runner.clamp_commit_header("feat: short"), "feat: short")
        self.assertEqual(
            runner.clamp_commit_header("one two three four five six", 15),
            "one two three",
        )
        self.assertEqual(
            runner.clamp_commit_header("a " + "b" * 30, 10),
            "a bbbbbbbb",
        )
        self.assertEqual(runner.clamp_commit_header("x" * 80, 20), "x" * 20)

    def test_validate_task_branch_protected_invalid_and_feature(self) -> None:
        for protected in ("main", "master", "production", "prod"):
            ok, reason = runner.validate_task_branch(protected, "staging")
            self.assertFalse(ok, protected)
            self.assertIn(protected, reason)
        ok, reason = runner.validate_task_branch("  production  ", "staging")
        self.assertFalse(ok)
        self.assertIn("protected", reason)

        # The default branch is allowed even when protected; empty means default.
        self.assertEqual(runner.validate_task_branch("main", "main"), (True, ""))
        self.assertEqual(runner.validate_task_branch("", "staging"), (True, ""))
        self.assertEqual(runner.validate_task_branch("   ", "staging"), (True, ""))

        checked: list[list[str]] = []

        def fake_run(cmd, *args, **kwargs):
            checked.append(list(cmd))
            rc = 0 if cmd[-1] == "feature/my-task" else 1
            stderr = "" if rc == 0 else "fatal: invalid ref"
            return subprocess.CompletedProcess(cmd, rc, "", stderr)

        with mock.patch.object(runner.subprocess, "run", side_effect=fake_run):
            self.assertEqual(
                runner.validate_task_branch(" feature/my-task ", "staging"), (True, "")
            )
            ok, reason = runner.validate_task_branch("bad..branch", "staging")
            self.assertFalse(ok)
            self.assertIn("invalid git branch name", reason)
            ok, reason = runner.validate_task_branch("bad branch", "staging")
            self.assertFalse(ok)
            self.assertIn("invalid git branch name", reason)

        self.assertEqual(
            checked[0], ["git", "check-ref-format", "--branch", "feature/my-task"]
        )
        self.assertEqual(len(checked), 3)
        self.assertTrue(all(cmd[0] == "git" for cmd in checked))

    def test_is_rate_limit_error_tokens(self) -> None:
        positive = (
            "HTTP 429",
            "Error: Too Many Requests",
            "rate limit exceeded",
            "RATE_LIMIT hit",
            "provider: proxy_provider_cooldown",
            "tokens per minute limit reached",
        )
        for text in positive:
            self.assertTrue(runner.is_rate_limit_error(text), text)
        for text in ("", "all good", "401 unauthorized"):
            self.assertFalse(runner.is_rate_limit_error(text), text)

        context_error = (
            "Request too large for model `x` on tokens per minute (TPM): Limit 8000"
        )
        self.assertFalse(runner.is_rate_limit_error(context_error))
        self.assertTrue(runner.is_context_length_error(context_error))
        self.assertFalse(runner.is_quota_error(context_error))
        self.assertEqual(runner.count_rate_limit_abort_hits(context_error + "\n" + context_error), 0)

        quota_error = "Quota Exceeded for model"
        self.assertFalse(runner.is_rate_limit_error(quota_error))
        self.assertTrue(runner.is_quota_error(quota_error))
        self.assertFalse(runner.is_context_length_error(quota_error))
        self.assertFalse(runner.is_rate_limit_error("HTTP 429 quota exceeded"))
        self.assertEqual(runner.count_rate_limit_abort_hits(quota_error + "\n" + quota_error), 0)

    def test_select_pass_wait_sec_idle_vs_retry_backoff(self) -> None:
        cfg = {"pause_when_idle_sec": 900, "pause_between_tasks_sec": 15}
        self.assertEqual(runner.select_pass_wait_sec([], cfg), 900)
        self.assertEqual(runner.select_pass_wait_sec(["idle", "skip"], cfg), 900)
        self.assertEqual(runner.select_pass_wait_sec(["retry_later"], cfg), 15)
        self.assertEqual(runner.select_pass_wait_sec(["error"], cfg), 15)
        self.assertEqual(runner.select_pass_wait_sec(["idle", "retry_later"], cfg), 15)
        self.assertEqual(runner.select_pass_wait_sec(["idle"], {"pause_when_idle_sec": 5}), 60)

        cfg_backoff = {
            "pause_when_idle_sec": 900,
            "pause_between_tasks_sec": 15,
            "retry_backoff_sec": 5,
            "retry_backoff_max_sec": 20,
        }
        self.assertEqual(runner.select_pass_wait_sec(["retry_later"], cfg_backoff), 5)
        self.assertEqual(
            runner.select_pass_wait_sec(["error"], {**cfg_backoff, "retry_backoff_sec": 60}), 20
        )
        self.assertEqual(
            runner.select_pass_wait_sec(["error"], {**cfg_backoff, "retry_backoff_sec": 0}), 1
        )

    def test_stash_find_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs = runner.LOGS_DIR
            runner.LOGS_DIR = t / "logs"
            try:
                repo = t / "repo"
                _init_repo(repo)
                (repo / "base.txt").write_text("wip-tracked\n", encoding="utf-8")
                (repo / "new.txt").write_text("wip-untracked\n", encoding="utf-8")
                subprocess.run(
                    ["git", "stash", "push", "-u", "-m", "ao-interrupted-my-task"],
                    cwd=repo,
                    check=True,
                    capture_output=True,
                )
                self.assertFalse(runner.git_is_dirty(repo))
                self.assertIsNone(runner.find_task_stash(repo, "other-task"))
                self.assertIsNotNone(runner.find_task_stash(repo, "my-task"))
                self.assertTrue(runner.restore_task_stash(repo, "my-task", "demo"))
                self.assertEqual((repo / "base.txt").read_text(encoding="utf-8"), "wip-tracked\n")
                self.assertEqual((repo / "new.txt").read_text(encoding="utf-8"), "wip-untracked\n")
                self.assertIsNone(runner.find_task_stash(repo, "my-task"))
            finally:
                runner.LOGS_DIR = orig_logs

    def test_recover_interrupted_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            repo = t / "demo-repo"
            human_repo = t / "human-repo"
            _init_repo(repo)
            _init_repo(human_repo)
            (repo / "base.txt").write_text("interrupted\n", encoding="utf-8")
            (repo / "untracked.txt").write_text("tmp\n", encoding="utf-8")
            (human_repo / "base.txt").write_text("human-wip\n", encoding="utf-8")

            qdir = t / "queues"
            qdir.mkdir()
            qfile = qdir / "demo.json"
            qfile.write_text(
                json.dumps(
                    [
                        {"task_id": "done-one", "title": "Done", "status": "in_progress"},
                        {"task_id": "interrupted-one", "title": "Interrupted", "status": "in_progress"},
                        {"task_id": "next-one", "title": "Next", "status": "pending"},
                    ]
                ),
                encoding="utf-8",
            )
            orig_logs, orig_state = runner.LOGS_DIR, runner.STATE_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state" / "state.json"
            try:
                cfg = {"queues_dir": str(qdir)}
                projects = [
                    {"name": "demo", "path": str(repo), "branch": "staging"},
                    {"name": "human", "path": str(human_repo), "branch": "staging"},
                ]
                state = {
                    "projects": {
                        "demo": {
                            "completed": [{"task_id": "done-one"}],
                            "blocked": [],
                            "active_task": {"task_id": "interrupted-one", "title": "Interrupted"},
                            "last_status": "coding:interrupted-one",
                        },
                        "human": {
                            "completed": [],
                            "blocked": [],
                            "active_task": None,
                            "last_status": "idle",
                        },
                    }
                }
                runner.recover_interrupted_state(projects, cfg, state, allow_dirty=False)

                items = json.loads(qfile.read_text(encoding="utf-8"))
                self.assertEqual(items[0]["status"], "done")
                self.assertEqual(items[1]["status"], "pending")
                self.assertIn("recovered_at", items[1])
                self.assertEqual(items[2]["status"], "pending")
                self.assertFalse(runner.git_is_dirty(repo))
                self.assertIsNone(state["projects"]["demo"]["active_task"])
                self.assertEqual(state["projects"]["demo"]["last_status"], "recovered:interrupted-one")
                patches = list(runner.LOGS_DIR.glob("demo-repo-interrupted-interrupted-one-*.patch"))
                self.assertEqual(len(patches), 1)
                self.assertTrue(runner.git_is_dirty(human_repo))
            finally:
                runner.LOGS_DIR, runner.STATE_PATH = orig_logs, orig_state

    def test_recover_interrupted_state_two_projects_simultaneously(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            qdir = t / "queues"
            qdir.mkdir()
            projects = []
            state_projects = {}
            queue_items = {}
            repos = {}
            for name in ("alpha", "beta"):
                repo = t / f"{name}-repo"
                _init_repo(repo)
                (repo / "base.txt").write_text(f"{name}-wip\n", encoding="utf-8")
                repos[name] = repo
                projects.append({"name": name, "path": str(repo), "branch": "staging"})
                task_id = f"{name}-interrupted"
                qfile = qdir / f"{name}.json"
                qfile.write_text(
                    json.dumps(
                        [
                            {"task_id": task_id, "title": f"{name} active", "status": "in_progress"},
                            {"task_id": f"{name}-pending", "title": "Pending", "status": "pending"},
                        ]
                    ),
                    encoding="utf-8",
                )
                queue_items[name] = qfile
                state_projects[name] = {
                    "completed": [],
                    "blocked": [],
                    "active_task": {"task_id": task_id, "title": f"{name} active"},
                    "last_status": f"coding:{task_id}",
                }

            orig_logs, orig_state, orig_lock = (
                runner.LOGS_DIR,
                runner.STATE_PATH,
                runner.STATE_LOCK_PATH,
            )
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state" / "state.json"
            runner.STATE_LOCK_PATH = t / "state" / "state.lock"
            try:
                cfg = {"queues_dir": str(qdir)}
                state = {"projects": state_projects, "daily_usage": {}, "idle_notified": False}
                runner.recover_interrupted_state(projects, cfg, state, allow_dirty=False)

                for name in ("alpha", "beta"):
                    task_id = f"{name}-interrupted"
                    items = json.loads(queue_items[name].read_text(encoding="utf-8"))
                    self.assertEqual(items[0]["status"], "pending")
                    self.assertIn("recovered_at", items[0])
                    self.assertEqual(items[0]["last_error"], "interrupted_before_completion")
                    self.assertEqual(items[1]["status"], "pending")
                    self.assertFalse(runner.git_is_dirty(repos[name]))
                    self.assertIsNone(state["projects"][name]["active_task"])
                    self.assertEqual(
                        state["projects"][name]["last_status"], f"recovered:{task_id}"
                    )
                    patches = list(
                        runner.LOGS_DIR.glob(f"{name}-repo-interrupted-{task_id}-*.patch")
                    )
                    self.assertEqual(len(patches), 1)
                saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
                for name in ("alpha", "beta"):
                    self.assertIsNone(saved["projects"][name]["active_task"])
                    self.assertEqual(
                        saved["projects"][name]["last_status"], f"recovered:{name}-interrupted"
                    )
            finally:
                runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = (
                    orig_logs,
                    orig_state,
                    orig_lock,
                )

    def test_recover_restores_clean_task_branch_without_active_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            repo = t / "demo-repo"
            _init_repo(repo)
            subprocess.run(
                ["git", "checkout", "-b", "feature/clean"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            qdir = t / "queues"
            qdir.mkdir()
            orig_logs, orig_state = runner.LOGS_DIR, runner.STATE_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state" / "state.json"
            try:
                state = {
                    "projects": {
                        "demo": {
                            "completed": [],
                            "blocked": [],
                            "active_task": None,
                            "last_status": "idle",
                            "branch_switch": {
                                "branch": "feature/clean",
                                "base_branch": "staging",
                                "task_id": "crashed-task",
                                "recorded_at": "2026-01-01T00:00:00Z",
                            },
                        }
                    }
                }
                projects = [{"name": "demo", "path": str(repo), "branch": "staging"}]
                runner.recover_interrupted_state(
                    projects, {"queues_dir": str(qdir)}, state, allow_dirty=False
                )
                self.assertEqual(runner.git_branch(repo), "staging")
                self.assertNotIn("branch_switch", state["projects"]["demo"])
                saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
                self.assertNotIn("branch_switch", saved["projects"]["demo"])
            finally:
                runner.LOGS_DIR, runner.STATE_PATH = orig_logs, orig_state

    def test_recover_restores_clean_task_branch_with_active_task(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            repo = t / "demo-repo"
            _init_repo(repo)
            subprocess.run(
                ["git", "checkout", "-b", "feature/clean"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            qdir = t / "queues"
            qdir.mkdir()
            orig_logs, orig_state = runner.LOGS_DIR, runner.STATE_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state" / "state.json"
            try:
                state = {
                    "projects": {
                        "demo": {
                            "completed": [],
                            "blocked": [],
                            "active_task": {
                                "task_id": "clean-active",
                                "title": "Clean Active",
                                "branch": "feature/clean",
                            },
                            "last_status": "coding:clean-active",
                        }
                    }
                }
                projects = [{"name": "demo", "path": str(repo), "branch": "staging"}]
                runner.recover_interrupted_state(
                    projects, {"queues_dir": str(qdir)}, state, allow_dirty=False
                )
                self.assertEqual(runner.git_branch(repo), "staging")
                self.assertIsNone(state["projects"]["demo"]["active_task"])
                self.assertEqual(
                    state["projects"]["demo"]["last_status"], "recovered:clean-active"
                )
                patches = list(runner.LOGS_DIR.glob("demo-repo-interrupted-clean-active-*.patch"))
                self.assertEqual(patches, [])
            finally:
                runner.LOGS_DIR, runner.STATE_PATH = orig_logs, orig_state

    def test_recover_stashes_dirty_active_task_branch_then_restores_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            repo = t / "demo-repo"
            _init_repo(repo)
            subprocess.run(
                ["git", "checkout", "-b", "feature/dirty"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            (repo / "base.txt").write_text("dirty-wip\n", encoding="utf-8")
            (repo / "untracked.txt").write_text("new-wip\n", encoding="utf-8")
            qdir = t / "queues"
            qdir.mkdir()
            orig_logs, orig_state = runner.LOGS_DIR, runner.STATE_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state" / "state.json"
            try:
                state = {
                    "projects": {
                        "demo": {
                            "completed": [],
                            "blocked": [],
                            "active_task": {
                                "task_id": "dirty-task",
                                "title": "Dirty Task",
                                "branch": "feature/dirty",
                            },
                            "last_status": "coding:dirty-task",
                        }
                    }
                }
                projects = [{"name": "demo", "path": str(repo), "branch": "staging"}]
                runner.recover_interrupted_state(
                    projects, {"queues_dir": str(qdir)}, state, allow_dirty=False
                )
                self.assertEqual(runner.git_branch(repo), "staging")
                self.assertFalse(runner.git_is_dirty(repo))
                self.assertEqual((repo / "base.txt").read_text(encoding="utf-8"), "v1\n")
                patches = list(runner.LOGS_DIR.glob("demo-repo-interrupted-dirty-task-*.patch"))
                self.assertEqual(len(patches), 1)
                self.assertIsNotNone(runner.find_task_stash(repo, "dirty-task"))
                self.assertIsNone(state["projects"]["demo"]["active_task"])
            finally:
                runner.LOGS_DIR, runner.STATE_PATH = orig_logs, orig_state

    def test_recover_dirty_without_active_task_warns_and_keeps_changes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            repo = t / "demo-repo"
            _init_repo(repo)
            subprocess.run(
                ["git", "checkout", "-b", "feature/dirty-no-task"],
                cwd=repo,
                check=True,
                capture_output=True,
            )
            (repo / "base.txt").write_text("human-wip\n", encoding="utf-8")
            qdir = t / "queues"
            qdir.mkdir()
            orig_logs, orig_state = runner.LOGS_DIR, runner.STATE_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state" / "state.json"
            try:
                state = {
                    "projects": {
                        "demo": {
                            "completed": [],
                            "blocked": [],
                            "active_task": None,
                            "last_status": "idle",
                        }
                    }
                }
                projects = [{"name": "demo", "path": str(repo), "branch": "staging"}]
                with mock.patch.object(runner, "log") as log_mock:
                    runner.recover_interrupted_state(
                        projects, {"queues_dir": str(qdir)}, state, allow_dirty=False
                    )
                self.assertEqual(runner.git_branch(repo), "feature/dirty-no-task")
                self.assertTrue(runner.git_is_dirty(repo))
                self.assertEqual((repo / "base.txt").read_text(encoding="utf-8"), "human-wip\n")
                logged = " ".join(str(call.args[0]) for call in log_mock.call_args_list)
                self.assertIn("RECOVERY WARNING", logged)
                self.assertIn("feature/dirty-no-task", logged)
                self.assertIn("dirty", logged.lower())
            finally:
                runner.LOGS_DIR, runner.STATE_PATH = orig_logs, orig_state

    def test_prune_old_logs_preserves_core_and_recent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = pathlib.Path(tmp) / "logs"
            logs.mkdir()
            old_ts = time.time() - (20 * 86400)
            core = logs / "runner.log"
            core_bak = logs / "runner.log.1"
            proxy_log = logs / "proxy.log"
            watchdog_log = logs / "watchdog.log"
            old_step = logs / "demo-coder-task-r1.log"
            old_patch = logs / "demo-blocked-task.patch"
            new_step = logs / "demo-coder-fresh-r1.log"
            for f in (core, core_bak, proxy_log, watchdog_log, old_step, old_patch, new_step):
                f.write_text("x\n", encoding="utf-8")
            for f in (core, core_bak, proxy_log, watchdog_log, old_step, old_patch):
                os.utime(f, (old_ts, old_ts))

            removed = runner.prune_old_logs(logs, retention_days=14)
            self.assertEqual(removed, 2)
            self.assertFalse(old_step.exists())
            self.assertFalse(old_patch.exists())
            self.assertTrue(core.exists())
            self.assertTrue(core_bak.exists())
            self.assertTrue(proxy_log.exists())
            self.assertTrue(watchdog_log.exists())
            self.assertTrue(new_step.exists())
            self.assertEqual(runner.prune_old_logs(logs, retention_days=0), 0)

    def test_log_rotation_creates_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs = runner.LOGS_DIR
            runner.LOGS_DIR = t / "logs"
            try:
                with mock.patch.object(runner, "_LOG_MAX_BYTES", 20), mock.patch.dict(
                    os.environ, {"AO_NO_STDOUT_LOG": "1"}
                ):
                    for i in range(6):
                        runner.log(f"line-{i:02d}-xxxxxxxxxx")
                logs = runner.LOGS_DIR
                self.assertTrue((logs / "runner.log").exists())
                self.assertTrue((logs / "runner.log.1").exists())
                self.assertTrue((logs / "runner.log.2").exists())
                self.assertTrue((logs / "runner.log.3").exists())
                self.assertFalse((logs / "runner.log.4").exists())
            finally:
                runner.LOGS_DIR = orig_logs

    def test_rotate_core_logs_copytruncate_preserves_active_append_handles(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = pathlib.Path(tmp) / "logs"
            logs.mkdir()
            proxy = logs / "proxy.log"
            watchdog = logs / "watchdog.log"
            proxy_lines = "".join(f"proxy-line-{i:02d}-xxxxxxxxxxxx\n" for i in range(5))
            watchdog_lines = "".join(
                f"watchdog-line-{i:02d}-xxxxxxxxxxxx\n" for i in range(5)
            )
            proxy.write_text(proxy_lines, encoding="utf-8")
            watchdog.write_text(watchdog_lines, encoding="utf-8")
            proxy_inode = proxy.stat().st_ino
            watchdog_inode = watchdog.stat().st_ino
            with proxy.open("a", encoding="utf-8") as proxy_handle, watchdog.open(
                "a", encoding="utf-8"
            ) as watchdog_handle:
                with mock.patch.object(runner, "_LOG_MAX_BYTES", 40):
                    self.assertEqual(runner.rotate_core_logs(logs), 2)
                self.assertEqual(proxy.stat().st_ino, proxy_inode)
                self.assertEqual(watchdog.stat().st_ino, watchdog_inode)
                self.assertEqual(
                    (logs / "proxy.log.1").read_text(encoding="utf-8"), proxy_lines
                )
                self.assertEqual(
                    (logs / "watchdog.log.1").read_text(encoding="utf-8"),
                    watchdog_lines,
                )
                self.assertEqual(proxy.read_text(encoding="utf-8"), "")
                self.assertEqual(watchdog.read_text(encoding="utf-8"), "")
                # Handles opened before rotation still append to the active path.
                proxy_handle.write("proxy-after-rotation\n")
                proxy_handle.flush()
                watchdog_handle.write("watchdog-after-rotation\n")
                watchdog_handle.flush()
                self.assertEqual(
                    proxy.read_text(encoding="utf-8"), "proxy-after-rotation\n"
                )
                self.assertEqual(
                    watchdog.read_text(encoding="utf-8"), "watchdog-after-rotation\n"
                )

    def test_rotate_core_logs_waits_for_complete_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = pathlib.Path(tmp) / "logs"
            logs.mkdir()
            proxy = logs / "proxy.log"
            original = "full-line-xxxxxxxxxxxx\npartial-no-newline"
            proxy.write_text(original, encoding="utf-8")
            with mock.patch.object(runner, "_LOG_MAX_BYTES", 10):
                self.assertEqual(runner.rotate_core_logs(logs), 0)
            self.assertEqual(proxy.read_text(encoding="utf-8"), original)
            self.assertFalse((logs / "proxy.log.1").exists())
            with proxy.open("a", encoding="utf-8") as fh:
                fh.write("-completed\n")
            with mock.patch.object(runner, "_LOG_MAX_BYTES", 10):
                self.assertEqual(runner.rotate_core_logs(logs), 1)
            self.assertEqual(
                (logs / "proxy.log.1").read_text(encoding="utf-8"),
                "full-line-xxxxxxxxxxxx\npartial-no-newline-completed\n",
            )
            self.assertEqual(proxy.read_text(encoding="utf-8"), "")

    def test_rotate_core_logs_aborts_on_partial_append_without_touching_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = pathlib.Path(tmp) / "logs"
            logs.mkdir()
            proxy = logs / "proxy.log"
            proxy.write_text("gen-old-0\n", encoding="utf-8")
            (logs / "proxy.log.1").write_text("prev-1\n", encoding="utf-8")
            (logs / "proxy.log.2").write_text("prev-2\n", encoding="utf-8")
            real_open = pathlib.Path.open
            appended = {"done": False}

            class _MidLineAppendFile:
                def __init__(self, inner: Any) -> None:
                    self._inner = inner

                def __enter__(self) -> "_MidLineAppendFile":
                    return self

                def __exit__(self, *exc: Any) -> bool:
                    self._inner.close()
                    return False

                def __getattr__(self, name: str) -> Any:
                    return getattr(self._inner, name)

                def read(self, *args: Any) -> bytes:
                    content = self._inner.read(*args)
                    if not appended["done"] and self._inner.tell() > 0:
                        appended["done"] = True
                        with real_open(proxy, "a", encoding="utf-8") as writer:
                            writer.write("partial-line-without-newline")
                    return content

            def hooked_open(self: pathlib.Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
                fh = real_open(self, mode, *args, **kwargs)
                if self == proxy and "r+" in mode:
                    return _MidLineAppendFile(fh)
                return fh

            with mock.patch.object(pathlib.Path, "open", hooked_open), mock.patch.object(
                runner, "_LOG_MAX_BYTES", 5
            ):
                self.assertEqual(runner.rotate_core_logs(logs), 0)
            self.assertTrue(appended["done"])
            expected_active = "gen-old-0\npartial-line-without-newline"
            self.assertEqual(proxy.read_text(encoding="utf-8"), expected_active)
            self.assertEqual(
                (logs / "proxy.log.1").read_text(encoding="utf-8"), "prev-1\n"
            )
            self.assertEqual(
                (logs / "proxy.log.2").read_text(encoding="utf-8"), "prev-2\n"
            )
            self.assertFalse((logs / "proxy.log.3").exists())
            self.assertEqual(
                [p.name for p in logs.iterdir() if p.name.endswith(".tmp")], []
            )
            # Once the writer completes the line, rotation shifts without loss/dupes.
            with proxy.open("a", encoding="utf-8") as fh:
                fh.write("-completed\n")
            with mock.patch.object(runner, "_LOG_MAX_BYTES", 5):
                self.assertEqual(runner.rotate_core_logs(logs), 1)
            self.assertEqual(
                (logs / "proxy.log.1").read_text(encoding="utf-8"),
                expected_active + "-completed\n",
            )
            self.assertEqual(
                (logs / "proxy.log.2").read_text(encoding="utf-8"), "prev-1\n"
            )
            self.assertEqual(
                (logs / "proxy.log.3").read_text(encoding="utf-8"), "prev-2\n"
            )
            self.assertEqual(proxy.read_text(encoding="utf-8"), "")

    def test_rotate_core_logs_bounded_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = pathlib.Path(tmp) / "logs"
            logs.mkdir()
            for name in ("proxy.log", "watchdog.log"):
                path = logs / name
                with mock.patch.object(runner, "_LOG_MAX_BYTES", 1):
                    for i in range(5):
                        with path.open("a", encoding="utf-8") as fh:
                            fh.write(f"{name}-gen-{i}\n")
                        self.assertEqual(runner.rotate_core_logs(logs), 1)
                self.assertFalse((logs / f"{name}.4").exists())
                for idx in range(1, 4):
                    self.assertTrue((logs / f"{name}.{idx}").exists())
                self.assertEqual(
                    (logs / f"{name}.1").read_text(encoding="utf-8").strip(),
                    f"{name}-gen-4",
                )
                self.assertEqual(
                    (logs / f"{name}.3").read_text(encoding="utf-8").strip(),
                    f"{name}-gen-2",
                )
                self.assertEqual(path.read_text(encoding="utf-8"), "")

    def test_log_triggers_aux_log_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs = runner.LOGS_DIR
            runner.LOGS_DIR = t / "logs"
            runner.LOGS_DIR.mkdir()
            try:
                (runner.LOGS_DIR / "proxy.log").write_text(
                    "proxy-line-xxxxxxxxxxxx\n", encoding="utf-8"
                )
                (runner.LOGS_DIR / "watchdog.log").write_text(
                    "watchdog-line-xxxxxxxxxxxx\n", encoding="utf-8"
                )
                with mock.patch.object(runner, "_LOG_MAX_BYTES", 20), mock.patch.dict(
                    os.environ, {"AO_NO_STDOUT_LOG": "1"}
                ):
                    runner.log("trigger-rotation")
                self.assertEqual(
                    (runner.LOGS_DIR / "proxy.log.1").read_text(encoding="utf-8"),
                    "proxy-line-xxxxxxxxxxxx\n",
                )
                self.assertEqual(
                    (runner.LOGS_DIR / "watchdog.log.1").read_text(encoding="utf-8"),
                    "watchdog-line-xxxxxxxxxxxx\n",
                )
                self.assertEqual(
                    (runner.LOGS_DIR / "proxy.log").read_text(encoding="utf-8"), ""
                )
                self.assertEqual(
                    (runner.LOGS_DIR / "watchdog.log").read_text(encoding="utf-8"), ""
                )
            finally:
                runner.LOGS_DIR = orig_logs

    def test_rotate_core_logs_runner_rename_and_prune_preserves_core_backups(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            logs = pathlib.Path(tmp) / "logs"
            logs.mkdir()
            (logs / "runner.log").write_text("runner-old\n", encoding="utf-8")
            (logs / "proxy.log").write_text("proxy-old\n", encoding="utf-8")
            (logs / "watchdog.log").write_text("watchdog-old\n", encoding="utf-8")
            with mock.patch.object(runner, "_LOG_MAX_BYTES", 5):
                self.assertEqual(runner.rotate_core_logs(logs), 3)
            self.assertFalse((logs / "runner.log").exists())
            self.assertEqual(
                (logs / "runner.log.1").read_text(encoding="utf-8"), "runner-old\n"
            )
            self.assertEqual(
                (logs / "proxy.log.1").read_text(encoding="utf-8"), "proxy-old\n"
            )
            self.assertEqual(
                (logs / "watchdog.log.1").read_text(encoding="utf-8"),
                "watchdog-old\n",
            )
            old_ts = time.time() - (20 * 86400)
            for path in logs.iterdir():
                if path.is_file():
                    os.utime(path, (old_ts, old_ts))
            removed = runner.prune_old_logs(logs, retention_days=14)
            self.assertEqual(removed, 0)
            for name in (
                "runner.log.1",
                "proxy.log",
                "proxy.log.1",
                "proxy.log.lock",
                "watchdog.log",
                "watchdog.log.1",
                "watchdog.log.lock",
            ):
                self.assertTrue((logs / name).exists(), name)

    def test_save_json_atomic_concurrent_writes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            target = t / "shared.json"
            errors: list[BaseException] = []
            barrier = threading.Barrier(8)

            def worker(idx: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    for iter_idx in range(25):
                        runner.save_json_atomic(
                            target, {"writer": idx, "iter": iter_idx, "payload": "x" * 200}
                        )
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10)
            self.assertEqual(errors, [])
            final = json.loads(target.read_text(encoding="utf-8"))
            self.assertIn("writer", final)
            self.assertIn("iter", final)
            self.assertEqual([p.name for p in t.iterdir()], ["shared.json"])

            with mock.patch.object(runner.os, "replace", side_effect=OSError("boom")):
                with self.assertRaises(OSError):
                    runner.save_json_atomic(t / "failed.json", {"a": 1})
            self.assertEqual([p.name for p in t.iterdir()], ["shared.json"])

    def test_save_state_concurrent_projects_preserved(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_state, orig_lock = runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            try:
                for use_project_name in (True, False):
                    if runner.STATE_PATH.exists():
                        runner.STATE_PATH.unlink()
                    errors: list[BaseException] = []
                    barrier = threading.Barrier(2)
                    iterations = 15

                    def worker(name: str) -> None:
                        st = {
                            "projects": {
                                name: {
                                    "completed": [],
                                    "blocked": [],
                                    "last_run": None,
                                    "last_status": "idle",
                                }
                            },
                            "daily_usage": {},
                            "idle_notified": False,
                        }
                        try:
                            barrier.wait(timeout=5)
                            for idx in range(iterations):
                                pstate = st["projects"][name]
                                pstate["completed"].append({"task_id": f"{name}-done-{idx}"})
                                if idx % 2 == 0:
                                    pstate["blocked"].append({"task_id": f"{name}-blocked-{idx}"})
                                pstate["last_status"] = f"{name}-status-{idx}"
                                if use_project_name:
                                    runner.save_state(st, project_name=name)
                                else:
                                    runner.save_state(st)
                        except BaseException as exc:
                            errors.append(exc)

                    threads = [
                        threading.Thread(target=worker, args=(name,))
                        for name in ("alpha", "beta")
                    ]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join(timeout=15)
                    self.assertEqual(errors, [])
                    saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
                    for name in ("alpha", "beta"):
                        self.assertIn(name, saved["projects"])
                        pstate = saved["projects"][name]
                        self.assertEqual(pstate["last_status"], f"{name}-status-{iterations - 1}")
                        self.assertEqual(
                            [item["task_id"] for item in pstate["completed"]],
                            [f"{name}-done-{idx}" for idx in range(iterations)],
                        )
                        self.assertEqual(
                            [item["task_id"] for item in pstate["blocked"]],
                            [f"{name}-blocked-{idx}" for idx in range(0, iterations, 2)],
                        )
            finally:
                runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_state, orig_lock

    def test_save_state_project_name_preserves_other_disk_projects(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_state, orig_lock = runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            try:
                runner.save_json_atomic(
                    runner.STATE_PATH,
                    {
                        "projects": {
                            "alpha": {
                                "completed": [{"task_id": "alpha-done"}],
                                "blocked": [{"task_id": "alpha-blocked"}],
                                "active_task": {"task_id": "alpha-active"},
                                "last_status": "coding:alpha-active",
                            },
                            "beta": {
                                "completed": [],
                                "blocked": [],
                                "active_task": None,
                                "last_status": "idle",
                            },
                        },
                        "daily_usage": {},
                        "idle_notified": False,
                    },
                )
                # Stale in-memory snapshot for alpha must not clobber alpha on disk
                # when beta is the project being saved.
                mem = {
                    "projects": {
                        "alpha": {
                            "completed": [],
                            "blocked": [],
                            "active_task": None,
                            "last_status": "idle",
                        },
                        "beta": {
                            "completed": [{"task_id": "beta-done"}],
                            "blocked": [],
                            "active_task": None,
                            "last_status": "pushed:beta-done",
                        },
                    },
                    "daily_usage": {},
                    "idle_notified": False,
                }
                runner.save_state(mem, project_name="beta")
                saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
                alpha = saved["projects"]["alpha"]
                self.assertEqual([i["task_id"] for i in alpha["completed"]], ["alpha-done"])
                self.assertEqual([i["task_id"] for i in alpha["blocked"]], ["alpha-blocked"])
                self.assertEqual(alpha["active_task"], {"task_id": "alpha-active"})
                self.assertEqual(alpha["last_status"], "coding:alpha-active")
                beta = saved["projects"]["beta"]
                self.assertEqual([i["task_id"] for i in beta["completed"]], ["beta-done"])
                self.assertEqual(beta["last_status"], "pushed:beta-done")
            finally:
                runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_state, orig_lock

    def test_sync_shared_state_reconciles_external_requeue_blocked_progress(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_state, orig_lock = runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            try:
                queue_path = t / "queue.json"
                runner.save_json_atomic(
                    queue_path,
                    [{"task_id": "task-one", "title": "Task One", "status": "pending"}],
                )
                # Disk state reflects a concurrent `--requeue` run in another process.
                runner.save_json_atomic(
                    runner.STATE_PATH,
                    {
                        "projects": {
                            "demo": {
                                "completed": [{"task_id": "done-external"}],
                                "blocked": [],
                            },
                            "other": {
                                "completed": [],
                                "blocked": [{"task_id": "other-blocked"}],
                            },
                        },
                        "daily_usage": {},
                        "idle_notified": False,
                    },
                )
                state: dict = {
                    "projects": {
                        "demo": {
                            "completed": [],
                            "blocked": [{"task_id": "task-one"}],
                            "last_status": "idle_queue_empty",
                            "active_task": None,
                        },
                        "other": {
                            "completed": [],
                            "blocked": [],
                        },
                    },
                    "daily_usage": {},
                    "idle_notified": False,
                }
                runner.sync_shared_state_from_disk(state, project_name="demo")
                demo = state["projects"]["demo"]
                self.assertEqual(demo["blocked"], [])
                self.assertEqual(demo["completed"], [{"task_id": "done-external"}])
                self.assertEqual(demo["last_status"], "idle_queue_empty")
                self.assertIsNone(demo["active_task"])
                # Other projects are untouched when syncing a single worker project.
                self.assertEqual(state["projects"]["other"]["blocked"], [])

                proj = {"name": "demo", "branch": "staging"}
                popped = runner.pop_next_queued_task(queue_path, proj, demo)
                self.assertIsNotNone(popped)
                assert popped is not None
                self.assertEqual(popped[1]["task_id"], "task-one")

                runner.sync_shared_state_from_disk(state)
                self.assertEqual(
                    state["projects"]["other"]["blocked"],
                    [{"task_id": "other-blocked"}],
                )
            finally:
                runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_state, orig_lock

    def test_record_model_call_concurrent_updates(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_state, orig_lock = runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            try:
                state: dict = {
                    "projects": {},
                    "daily_usage": {},
                    "idle_notified": False,
                }
                thread_count = 6
                calls_per_thread = 5
                errors: list[BaseException] = []
                barrier = threading.Barrier(thread_count)

                def worker() -> None:
                    try:
                        barrier.wait(timeout=5)
                        for _ in range(calls_per_thread):
                            runner.record_model_call(state, "opencode/demo-free")
                    except BaseException as exc:
                        errors.append(exc)

                threads = [threading.Thread(target=worker) for _ in range(thread_count)]
                for th in threads:
                    th.start()
                for th in threads:
                    th.join(timeout=15)
                self.assertEqual(errors, [])
                expected = thread_count * calls_per_thread
                saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
                day = saved["daily_usage"][runner.today_str()]
                self.assertEqual(day["total_calls"], expected)
                self.assertEqual(day["opencode_free_calls"], expected)
                self.assertEqual(day["by_model"]["opencode/demo-free"], expected)
                mem_day = state["daily_usage"][runner.today_str()]
                self.assertEqual(mem_day["total_calls"], expected)
            finally:
                runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_state, orig_lock

    def test_log_concurrent_lines_and_rotation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs = runner.LOGS_DIR
            runner.LOGS_DIR = t / "logs"
            try:
                thread_count = 4
                lines_per_thread = 5
                errors: list[BaseException] = []
                barrier = threading.Barrier(thread_count)

                def worker(idx: int) -> None:
                    try:
                        barrier.wait(timeout=5)
                        for j in range(lines_per_thread):
                            runner.log(f"thread-{idx:02d}-line-{j:02d}")
                    except BaseException as exc:
                        errors.append(exc)

                with mock.patch.object(runner, "_LOG_MAX_BYTES", 400), mock.patch.dict(
                    os.environ, {"AO_NO_STDOUT_LOG": "1"}
                ):
                    threads = [
                        threading.Thread(target=worker, args=(i,))
                        for i in range(thread_count)
                    ]
                    for th in threads:
                        th.start()
                    for th in threads:
                        th.join(timeout=10)
                self.assertEqual(errors, [])
                log_files = [
                    p
                    for p in runner.LOGS_DIR.iterdir()
                    if p.is_file()
                    and (p.name == "runner.log" or p.name.startswith("runner.log."))
                    and not p.name.endswith(".lock")
                ]
                self.assertTrue(log_files)
                markers: list[str] = []
                for path in log_files:
                    for line in path.read_text(encoding="utf-8").splitlines():
                        match = re.fullmatch(r"\[[^\]]+\] (thread-\d{2}-line-\d{2})", line)
                        self.assertIsNotNone(match, f"malformed log line: {line!r}")
                        markers.append(match.group(1))
                expected = {
                    f"thread-{idx:02d}-line-{j:02d}"
                    for idx in range(thread_count)
                    for j in range(lines_per_thread)
                }
                self.assertEqual(len(markers), len(expected))
                self.assertEqual(set(markers), expected)
            finally:
                runner.LOGS_DIR = orig_logs

    def test_update_queue_item_status_concurrent(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            qpath = t / "queue.json"
            count = 12
            items = [
                {"task_id": f"task-{idx}", "title": f"Task {idx}", "status": "pending"}
                for idx in range(count)
            ]
            runner.save_json_atomic(qpath, items)
            proj = {"name": "demo", "branch": "staging"}
            errors: list[BaseException] = []
            barrier = threading.Barrier(count)

            def worker(idx: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    runner.update_queue_item_status(
                        qpath, f"task-{idx}", proj, "done", {"last_error": f"err-{idx}"}
                    )
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10)
            self.assertEqual(errors, [])
            updated = json.loads(qpath.read_text(encoding="utf-8"))
            self.assertEqual(len(updated), count)
            for idx in range(count):
                self.assertEqual(updated[idx]["task_id"], f"task-{idx}")
                self.assertEqual(updated[idx]["status"], "done")
                self.assertEqual(updated[idx]["last_error"], f"err-{idx}")

    def test_update_queue_item_status_targets_task_id_after_reorder_and_preserves_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            qpath = t / "queue.json"
            proj = {"name": "demo", "branch": "staging"}
            wrapper = {
                "schema": 2,
                "meta": {"owner": "ops", "keep": [1, 2, 3]},
                "tasks": [
                    {"task_id": "task-a", "title": "A", "status": "done", "custom_a": True},
                    {"task_id": "task-b", "title": "B", "status": "in_progress", "custom_b": {"x": 1}},
                    {"task_id": "task-c", "title": "C", "status": "pending", "custom_c": "keep"},
                ],
            }
            runner.save_json_atomic(qpath, wrapper)

            # Simulate cleanup/archiving + reorder shifting task-b from index 1 to 0.
            with runner.queue_lock(qpath):
                items, wrapper_doc = runner.load_queue_document(qpath)
                items = [items[1], items[2]]  # task-a archived/removed, task-b now index 0
                items[0]["status"] = "pending"
                runner.save_queue(qpath, items, wrapper_doc)

            # Update by task_id: body must hit task-b, never the shifted index 1 (task-c).
            runner.update_queue_item_status(
                qpath, "task-b", proj, "done", {"commit_msg": "done-b", "remove_me": None}
            )
            doc = json.loads(qpath.read_text(encoding="utf-8"))
            self.assertIsInstance(doc, dict)
            self.assertEqual(doc["schema"], 2)
            self.assertEqual(doc["meta"], {"owner": "ops", "keep": [1, 2, 3]})
            by_id = {i["task_id"]: i for i in doc["tasks"]}
            self.assertEqual(by_id["task-b"]["status"], "done")
            self.assertEqual(by_id["task-b"]["commit_msg"], "done-b")
            self.assertEqual(by_id["task-b"]["custom_b"], {"x": 1})
            self.assertEqual(by_id["task-c"]["status"], "pending")
            self.assertEqual(by_id["task-c"]["custom_c"], "keep")

            # Unknown task_id must be a no-op, not touch another item.
            before = qpath.read_text(encoding="utf-8")
            runner.update_queue_item_status(qpath, "missing-task", proj, "blocked")
            self.assertEqual(qpath.read_text(encoding="utf-8"), before)

    def test_update_queue_item_status_concurrent_preserves_wrapper_and_unknown_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            qpath = t / "queue.json"
            count = 8
            wrapper = {
                "format": "v2",
                "custom_meta": {"trace": "abc"},
                "tasks": [
                    {
                        "task_id": f"task-{idx}",
                        "title": f"Task {idx}",
                        "status": "pending",
                        "unknown_field": f"keep-{idx}",
                    }
                    for idx in range(count)
                ],
            }
            runner.save_json_atomic(qpath, wrapper)
            proj = {"name": "demo", "branch": "staging"}
            errors: list[BaseException] = []
            barrier = threading.Barrier(count)

            def worker(idx: int) -> None:
                try:
                    barrier.wait(timeout=5)
                    runner.update_queue_item_status(
                        qpath, f"task-{idx}", proj, "done", {"last_error": f"err-{idx}"}
                    )
                except BaseException as exc:
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(count)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10)
            self.assertEqual(errors, [])
            doc = json.loads(qpath.read_text(encoding="utf-8"))
            self.assertIsInstance(doc, dict)
            self.assertEqual(doc["format"], "v2")
            self.assertEqual(doc["custom_meta"], {"trace": "abc"})
            for idx, item in enumerate(doc["tasks"]):
                self.assertEqual(item["task_id"], f"task-{idx}")
                self.assertEqual(item["status"], "done")
                self.assertEqual(item["last_error"], f"err-{idx}")
                self.assertEqual(item["unknown_field"], f"keep-{idx}")

    def test_pop_claim_is_atomic_under_queue_lock_and_preserves_wrapper(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            qpath = t / "queue.json"
            wrapper = {
                "version": 3,
                "meta": {"owner": "ops"},
                "tasks": [
                    {
                        "task_id": "only-task",
                        "title": "Only",
                        "status": "pending",
                        "unknown_field": {"keep": True},
                    }
                ],
            }
            runner.save_json_atomic(qpath, wrapper)
            proj = {"name": "demo", "branch": "staging"}
            pstate = {"completed": [], "blocked": []}

            claims: list[str] = []
            claims_lock = threading.Lock()
            barrier = threading.Barrier(6)

            def worker() -> None:
                barrier.wait(timeout=5)
                popped = runner.pop_next_queued_task(qpath, proj, pstate, claim=True)
                if popped is not None:
                    with claims_lock:
                        claims.append(popped[1]["task_id"])

            threads = [threading.Thread(target=worker) for _ in range(6)]
            for th in threads:
                th.start()
            for th in threads:
                th.join(timeout=10)
            self.assertEqual(claims, ["only-task"])

            doc = json.loads(qpath.read_text(encoding="utf-8"))
            self.assertIsInstance(doc, dict)
            self.assertEqual(doc["version"], 3)
            self.assertEqual(doc["meta"], {"owner": "ops"})
            self.assertEqual(doc["tasks"][0]["status"], "in_progress")
            self.assertEqual(doc["tasks"][0]["unknown_field"], {"keep": True})

            # Already claimed -> no other caller can select it.
            self.assertIsNone(runner.pop_next_queued_task(qpath, proj, pstate, claim=True))

    def test_save_state_merges_daily_usage_and_cooldowns(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_state, orig_lock = runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            try:
                future = time.time() + 300
                runner.save_json_atomic(
                    runner.STATE_PATH,
                    {
                        "projects": {},
                        "daily_usage": {
                            "2026-12-31": {"total_calls": 10, "opencode_free_calls": 2, "by_model": {"m": 10}}
                        },
                        "model_cooldowns": {"m-fb": future, "expired": 1.0},
                    },
                )
                mem = {
                    "projects": {"demo": {"last_status": "idle"}},
                    "daily_usage": {"2026-12-31": {"total_calls": 4, "opencode_free_calls": 0, "by_model": {"m": 4}}},
                    "model_cooldowns": {},
                }
                runner.save_state(mem)
                saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
                self.assertEqual(saved["daily_usage"]["2026-12-31"]["total_calls"], 10)
                self.assertEqual(saved["model_cooldowns"]["m-fb"], future)
                self.assertNotIn("expired", saved["model_cooldowns"])
                self.assertEqual(saved["projects"]["demo"]["last_status"], "idle")
            finally:
                runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_state, orig_lock

    def test_save_state_prunes_mem_cooldowns_and_tolerates_malformed_daily(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_state, orig_lock = runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            try:
                now = time.time()
                future_disk = now + 300.0
                future_mem = now + 600.0
                expired_mem = now - 60.0
                runner.save_json_atomic(
                    runner.STATE_PATH,
                    {
                        "projects": {},
                        "daily_usage": {"bad-day": {"total_calls": "not-an-int"}},
                        "model_cooldowns": {"disk-active": future_disk},
                    },
                )
                mem = {
                    "projects": {},
                    "daily_usage": {},
                    "model_cooldowns": {
                        "mem-expired": expired_mem,
                        "mem-active": future_mem,
                        "bad": "not-a-float",
                    },
                }
                runner.save_state(mem)
                saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
                self.assertNotIn("mem-expired", saved["model_cooldowns"])
                self.assertNotIn("bad", saved["model_cooldowns"])
                self.assertEqual(saved["model_cooldowns"]["disk-active"], future_disk)
                self.assertEqual(saved["model_cooldowns"]["mem-active"], future_mem)
            finally:
                runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_state, orig_lock

    def test_skip_status_does_not_rewrite_state_when_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs, orig_state, orig_lock = runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            try:
                proj = {"name": "missing", "path": str(t / "nope"), "branch": "staging"}
                state: dict = {"projects": {}, "daily_usage": {}, "idle_notified": False}
                with mock.patch.object(runner, "save_state", wraps=runner.save_state) as spy:
                    self.assertEqual(
                        runner.run_project_cycle(proj, {"queue_only": True}, state, False, True, False),
                        "skip",
                    )
                    self.assertEqual(spy.call_count, 1)
                    self.assertEqual(
                        runner.run_project_cycle(proj, {"queue_only": True}, state, False, True, False),
                        "skip",
                    )
                    self.assertEqual(spy.call_count, 1)

                repo = t / "dirty-repo"
                _init_repo(repo)
                (repo / "base.txt").write_text("dirty\n", encoding="utf-8")
                dirty_proj = {"name": "dirty", "path": str(repo), "branch": "staging"}
                with mock.patch.object(runner, "save_state", wraps=runner.save_state) as spy:
                    self.assertEqual(
                        runner.run_project_cycle(dirty_proj, {"queue_only": True}, state, False, True, False),
                        "skip",
                    )
                    self.assertEqual(spy.call_count, 1)
                    self.assertEqual(
                        runner.run_project_cycle(dirty_proj, {"queue_only": True}, state, False, True, False),
                        "skip",
                    )
                    self.assertEqual(spy.call_count, 1)
            finally:
                runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_logs, orig_state, orig_lock

    def test_skip_reason_logged_once_per_process(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs, orig_state, orig_lock = runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state.json"
            runner.STATE_LOCK_PATH = t / "state.lock"
            runner._LAST_LOGGED_SKIP.pop("gone", None)
            try:
                proj = {"name": "gone", "path": str(t / "nope"), "branch": "staging"}
                state: dict = {"projects": {}, "daily_usage": {}, "idle_notified": False}
                with mock.patch.object(runner, "log") as log_mock:
                    runner.run_project_cycle(proj, {"queue_only": True}, state, False, True, False)
                    self.assertEqual(log_mock.call_count, 1)
                    runner.run_project_cycle(proj, {"queue_only": True}, state, False, True, False)
                    self.assertEqual(log_mock.call_count, 1)
                    # Simulated process restart: persisted last_status matches, still log once.
                    runner._LAST_LOGGED_SKIP.clear()
                    runner.run_project_cycle(proj, {"queue_only": True}, state, False, True, False)
                    self.assertEqual(log_mock.call_count, 2)
            finally:
                runner._LAST_LOGGED_SKIP.pop("gone", None)
                runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_logs, orig_state, orig_lock

    def test_check_preflight_guards(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp)
            day = runner.today_str()
            with mock.patch.object(runner, "disk_free_percent", return_value=10.0):
                ok, reason = runner.check_preflight_guards({"min_free_disk_pct": 15}, {}, p)
                self.assertFalse(ok)
                self.assertTrue(reason.startswith("low_disk:"))
            with mock.patch.object(runner, "disk_free_percent", return_value=50.0), mock.patch.object(
                runner, "battery_status", return_value=runner.BatteryStatus(True, None, False)
            ):
                ok, reason = runner.check_preflight_guards({"pause_on_battery": True}, {}, p)
                self.assertEqual((ok, reason), (False, "on_battery"))
                ok2, reason2 = runner.check_preflight_guards({"pause_on_battery": False}, {}, p)
                self.assertEqual((ok2, reason2), (True, ""))
                ok3, reason3 = runner.check_preflight_guards(
                    {"max_calls_per_day": 5}, {"daily_usage": {day: {"total_calls": 5}}}, p
                )
                self.assertEqual((ok3, reason3), (False, "daily_call_cap:5/5"))

            p2 = p / "other"
            p2.mkdir()
            with mock.patch.object(
                runner, "disk_free_percent", side_effect=lambda path: 5.0 if path == p2 else 50.0
            ):
                ok4, reason4 = runner.check_preflight_guards({"min_free_disk_pct": 15}, {}, [p, p2])
                self.assertFalse(ok4)
                self.assertTrue(reason4.startswith("low_disk:"))
            with mock.patch.object(runner, "disk_free_percent", side_effect=OSError("stat failed")):
                ok5, reason5 = runner.check_preflight_guards({"min_free_disk_pct": 15}, {}, p)
                self.assertEqual((ok5, reason5), (True, ""))
            self.assertEqual(
                runner.guard_reason_key("low_disk:14.2%<15.0%"),
                runner.guard_reason_key("low_disk:13.1%<15.0%"),
            )

    def test_wait_for_queue_or_stop_wakes_on_queue_change(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            qdir = t / "queues"
            sdir = t / "state"
            qdir.mkdir()
            sdir.mkdir()
            orig_state, orig_stop = runner.STATE_PATH, runner.STOP_SENTINEL
            runner.STATE_PATH = sdir / "state.json"
            runner.STOP_SENTINEL = sdir / "stop.requested"
            runner._STOP_SIGNALED = False
            runner._STOP_EVENT.clear()
            try:
                def touch_queue() -> None:
                    time.sleep(0.2)
                    (qdir / "demo.json").write_text("[]\n", encoding="utf-8")

                t0 = time.monotonic()
                th = threading.Thread(target=touch_queue, daemon=True)
                th.start()
                stopped = runner.wait_for_queue_or_stop(5, qdir, watch_queues=True)
                elapsed = time.monotonic() - t0
                th.join(timeout=2)
                self.assertFalse(stopped)
                self.assertLess(elapsed, 3.0)

                def touch_stop() -> None:
                    time.sleep(0.2)
                    runner.STOP_SENTINEL.write_text("", encoding="utf-8")

                t1 = time.monotonic()
                th2 = threading.Thread(target=touch_stop, daemon=True)
                th2.start()
                stopped2 = runner.wait_for_queue_or_stop(5, qdir, watch_queues=True)
                elapsed2 = time.monotonic() - t1
                th2.join(timeout=2)
                self.assertTrue(stopped2)
                self.assertLess(elapsed2, 3.0)
            finally:
                runner.STATE_PATH, runner.STOP_SENTINEL = orig_state, orig_stop
                runner._STOP_SIGNALED = False
                runner._STOP_EVENT.clear()

    def test_wait_for_explicit_queue_file_and_signal(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            qdir = t / "custom-queues"
            qdir.mkdir()
            qfile = qdir / "tasks.json"
            sdir = t / "state"
            sdir.mkdir()
            orig_state, orig_stop = runner.STATE_PATH, runner.STOP_SENTINEL
            runner.STATE_PATH = sdir / "state.json"
            runner.STOP_SENTINEL = sdir / "stop.requested"
            runner._STOP_SIGNALED = False
            runner._STOP_EVENT.clear()
            old_sigterm = signal.getsignal(signal.SIGTERM)
            try:
                def write_custom_queue() -> None:
                    time.sleep(0.2)
                    qfile.write_text("[]\n", encoding="utf-8")

                t0 = time.monotonic()
                th = threading.Thread(target=write_custom_queue, daemon=True)
                th.start()
                stopped = runner.wait_for_queue_or_stop(5, [qfile], watch_queues=True)
                elapsed = time.monotonic() - t0
                th.join(timeout=2)
                self.assertFalse(stopped)
                self.assertLess(elapsed, 3.0)

                signal.signal(signal.SIGTERM, runner._handle_stop_signal)

                def send_signal() -> None:
                    time.sleep(0.2)
                    os.kill(os.getpid(), signal.SIGTERM)

                t1 = time.monotonic()
                th2 = threading.Thread(target=send_signal, daemon=True)
                th2.start()
                stopped2 = runner.wait_for_queue_or_stop(5, [qfile], watch_queues=True)
                elapsed2 = time.monotonic() - t1
                th2.join(timeout=2)
                self.assertTrue(stopped2)
                self.assertLess(elapsed2, 3.0)
            finally:
                signal.signal(signal.SIGTERM, old_sigterm)
                runner.STATE_PATH, runner.STOP_SENTINEL = orig_state, orig_stop
                runner._STOP_SIGNALED = False
                runner._STOP_EVENT.clear()
                if runner._STOP_PIPE is not None:
                    runner._drain_fd(runner._STOP_PIPE[0])

    def test_main_once_guard_exits_nonzero_without_running(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            base = t / "base"
            base.mkdir()
            state_path = t / "state" / "state.json"
            state_path.parent.mkdir()
            runner.save_json_atomic(
                state_path,
                {
                    "projects": {},
                    "daily_usage": {runner.today_str(): {"total_calls": 1}},
                    "idle_notified": False,
                },
            )
            cfg_path = t / "projects.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "min_free_disk_pct": 0,
                        "max_calls_per_day": 1,
                        "projects": [
                            {"name": "demo", "path": str(t / "repo"), "branch": "staging", "enabled": True}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            orig = (
                runner.BASE_DIR,
                runner.STATE_PATH,
                runner.STATE_LOCK_PATH,
                runner.STOP_SENTINEL,
                runner.LOGS_DIR,
            )
            old_term, old_int = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
            runner.BASE_DIR = base
            runner.STATE_PATH = state_path
            runner.STATE_LOCK_PATH = state_path.with_name("state.lock")
            runner.STOP_SENTINEL = state_path.with_name("stop.requested")
            runner.LOGS_DIR = t / "logs"
            try:
                with mock.patch.object(runner, "wait_for_proxy", return_value=True), mock.patch.object(
                    runner, "recover_interrupted_state"
                ), mock.patch.object(runner, "run_project_cycle") as cycle, mock.patch.dict(
                    os.environ, {"AO_NO_STDOUT_LOG": "1"}
                ), mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path), "--once"]):
                    rc = runner.main()
                self.assertEqual(rc, 1)
                cycle.assert_not_called()
            finally:
                signal.signal(signal.SIGTERM, old_term)
                signal.signal(signal.SIGINT, old_int)
                (
                    runner.BASE_DIR,
                    runner.STATE_PATH,
                    runner.STATE_LOCK_PATH,
                    runner.STOP_SENTINEL,
                    runner.LOGS_DIR,
                ) = orig

    def test_main_max_tasks_exits_with_code_10(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            base = t / "base"
            base.mkdir()
            state_path = t / "state" / "state.json"
            state_path.parent.mkdir()
            runner.save_json_atomic(
                state_path,
                {"projects": {}, "daily_usage": {}, "idle_notified": False},
            )
            cfg_path = t / "projects.json"
            cfg_path.write_text(
                json.dumps(
                    {
                        "min_free_disk_pct": 0,
                        "max_tasks_per_run": 1,
                        "projects": [
                            {"name": "demo", "path": str(t / "repo"), "branch": "staging", "enabled": True}
                        ],
                    }
                ),
                encoding="utf-8",
            )
            orig = (
                runner.BASE_DIR,
                runner.STATE_PATH,
                runner.STATE_LOCK_PATH,
                runner.STOP_SENTINEL,
                runner.LOGS_DIR,
            )
            old_term, old_int = signal.getsignal(signal.SIGTERM), signal.getsignal(signal.SIGINT)
            runner.BASE_DIR = base
            runner.STATE_PATH = state_path
            runner.STATE_LOCK_PATH = state_path.with_name("state.lock")
            runner.STOP_SENTINEL = state_path.with_name("stop.requested")
            runner.LOGS_DIR = t / "logs"
            try:
                with mock.patch.object(runner, "wait_for_proxy", return_value=True), mock.patch.object(
                    runner, "recover_interrupted_state"
                ), mock.patch.object(runner, "run_project_cycle", return_value="done") as cycle, mock.patch.dict(
                    os.environ, {"AO_NO_STDOUT_LOG": "1"}
                ), mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path)]):
                    rc = runner.main()
                self.assertEqual(rc, 10)
                self.assertEqual(cycle.call_count, 1)
            finally:
                signal.signal(signal.SIGTERM, old_term)
                signal.signal(signal.SIGINT, old_int)
                (
                    runner.BASE_DIR,
                    runner.STATE_PATH,
                    runner.STATE_LOCK_PATH,
                    runner.STOP_SENTINEL,
                    runner.LOGS_DIR,
                ) = orig

    def test_queue_watch_paths_cover_project_queue_locations(self) -> None:
        cfg = {"queues_dir": "/tmp/ao-queues-example"}
        projects = [
            {"name": "alpha", "path": "/tmp/ao-repo-alpha"},
            {"name": "beta", "path": "/tmp/ao-repo-beta", "tasks_file": "~/beta-tasks.json"},
        ]
        paths = {str(p) for p in runner.queue_watch_paths(projects, cfg)}
        self.assertIn("/tmp/ao-queues-example", paths)
        self.assertIn("/tmp/ao-queues-example/alpha.json", paths)
        self.assertIn(str(pathlib.Path("/tmp/ao-repo-alpha") / "tasks.json"), paths)
        self.assertIn(str(pathlib.Path("~/beta-tasks.json").expanduser()), paths)

    def test_invoke_opencode_standalone_flag(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs, orig_state, orig_lock = runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH
            runner.LOGS_DIR = t / "logs"
            runner.STATE_PATH = t / "state" / "state.json"
            runner.STATE_LOCK_PATH = t / "state" / "state.lock"
            repo = t / "demo-repo"
            try:
                cfg = {
                    "primary_model": "tokenrouter-local/demo-free",
                    "fallback_models": [],
                    "opencode_timeout_sec": 5,
                    "opencode_standalone": False,
                }
                state: dict = {"projects": {}, "daily_usage": {}, "idle_notified": False}
                fake = subprocess.CompletedProcess([], 0, "ok\n", "")
                with mock.patch.object(runner, "run_cmd", return_value=fake) as m:
                    ok, _, _ = runner.invoke_opencode(repo, "ao-coder", "prompt", cfg, state, "label")
                    self.assertTrue(ok)
                    cmd = m.call_args.args[0]
                    self.assertNotIn("--standalone", cmd)
                    self.assertIn("--agent", cmd)
                    self.assertIn("ao-coder", cmd)

                cfg["opencode_standalone"] = True
                with mock.patch.object(runner, "run_cmd", return_value=fake) as m:
                    ok, _, _ = runner.invoke_opencode(repo, "ao-coder", "prompt", cfg, state, "label2")
                    self.assertTrue(ok)
                    self.assertIn("--standalone", m.call_args.args[0])
            finally:
                runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = orig_logs, orig_state, orig_lock

    def test_is_on_battery_parses_macos_pmset(self) -> None:
        with mock.patch.object(runner.sys, "platform", "darwin"), mock.patch.object(
            runner.shutil, "which", return_value="/usr/bin/pmset"
        ):
            with mock.patch.object(
                runner.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "Now drawing from 'Battery Power'\n", ""),
            ):
                self.assertIs(runner.is_on_battery(), True)
            with mock.patch.object(
                runner.subprocess,
                "run",
                return_value=subprocess.CompletedProcess([], 0, "Now drawing from 'AC Power'\n", ""),
            ):
                self.assertIs(runner.is_on_battery(), False)
            with mock.patch.object(
                runner.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "err")
            ):
                self.assertIsNone(runner.is_on_battery())
            with mock.patch.object(runner.subprocess, "run", side_effect=OSError("no pmset")):
                self.assertIsNone(runner.is_on_battery())

    def test_parse_pmset_battery_percent_and_charging(self) -> None:
        discharging = (
            "Now drawing from 'Battery Power'\n"
            " -InternalBattery-0 (id=1234)\t14%; discharging; 2:05 remaining present: true\n"
        )
        status = runner.parse_pmset_battery(discharging)
        self.assertEqual(status, runner.BatteryStatus(True, 14, False))

        high = (
            "Now drawing from 'Battery Power'\n"
            " -InternalBattery-0 (id=1234)\t82%; discharging; 4:30 remaining present: true\n"
        )
        self.assertEqual(runner.parse_pmset_battery(high), runner.BatteryStatus(True, 82, False))

        ac_charged = (
            "Now drawing from 'AC Power'\n"
            " -InternalBattery-0 (id=1234)\t100%; charged; 0:00 remaining present: true\n"
        )
        self.assertEqual(runner.parse_pmset_battery(ac_charged), runner.BatteryStatus(False, 100, False))

        ac_charging = (
            "Now drawing from 'AC Power'\n"
            " -InternalBattery-0 (id=1234)\t41%; charging; 0:45 remaining present: true\n"
        )
        self.assertEqual(runner.parse_pmset_battery(ac_charging), runner.BatteryStatus(False, 41, True))

        self.assertEqual(
            runner.parse_pmset_battery("unknown output"), runner.BatteryStatus(None, None, None)
        )
        self.assertEqual(runner.parse_pmset_battery(""), runner.BatteryStatus(None, None, None))

    def test_battery_status_returns_percent_from_mocked_macos_and_linux(self) -> None:
        mac_out = (
            "Now drawing from 'Battery Power'\n"
            " -InternalBattery-0 (id=1)\t35%; discharging; 3:10 remaining present: true\n"
        )
        with mock.patch.object(runner.sys, "platform", "darwin"), mock.patch.object(
            runner.shutil, "which", return_value="/usr/bin/pmset"
        ), mock.patch.object(
            runner.subprocess,
            "run",
            return_value=subprocess.CompletedProcess([], 0, mac_out, ""),
        ):
            self.assertEqual(runner.battery_status(), runner.BatteryStatus(True, 35, False))

        with tempfile.TemporaryDirectory() as tmp:
            ps = pathlib.Path(tmp) / "power_supply"
            ps.mkdir()
            bat = ps / "BAT0"
            bat.mkdir()
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "status").write_text("Discharging\n", encoding="utf-8")
            (bat / "capacity").write_text("64\n", encoding="utf-8")
            (ps / "AC").mkdir()
            (ps / "AC" / "type").write_text("Mains\n", encoding="utf-8")
            (ps / "AC" / "online").write_text("0\n", encoding="utf-8")
            with mock.patch.object(runner.sys, "platform", "linux"), mock.patch.object(
                runner,
                "_linux_power_supply_status",
                return_value=runner._linux_power_supply_status(ps),
            ) as spy:
                status = runner.battery_status()
            self.assertEqual(status, runner.BatteryStatus(True, 64, False))
            spy.assert_called_once_with(pathlib.Path("/sys/class/power_supply"))

    def test_linux_power_supply_battery_detection(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ps = pathlib.Path(tmp) / "power_supply"
            ps.mkdir()

            def add_supply(name: str, kind: str, **attrs: str) -> None:
                d = ps / name
                d.mkdir()
                (d / "type").write_text(kind + "\n", encoding="utf-8")
                for key, value in attrs.items():
                    (d / key).write_text(value + "\n", encoding="utf-8")

            add_supply("BAT0", "Battery", status="Discharging", capacity="13")
            add_supply("AC", "Mains", online="0")
            self.assertIs(runner._linux_power_supply_on_battery(ps), True)
            self.assertEqual(
                runner._linux_power_supply_status(ps), runner.BatteryStatus(True, 13, False)
            )

            (ps / "AC" / "online").write_text("1\n", encoding="utf-8")
            self.assertIs(runner._linux_power_supply_on_battery(ps), False)
            self.assertEqual(
                runner._linux_power_supply_status(ps), runner.BatteryStatus(False, 13, False)
            )

            (ps / "AC" / "online").write_text("0\n", encoding="utf-8")
            (ps / "BAT0" / "status").write_text("Charging\n", encoding="utf-8")
            (ps / "BAT0" / "capacity").write_text("77\n", encoding="utf-8")
            self.assertIs(runner._linux_power_supply_on_battery(ps), False)
            self.assertEqual(
                runner._linux_power_supply_status(ps), runner.BatteryStatus(False, 77, True)
            )

            # USB-C/Wireless supply counts as external power even without a "Mains" node.
            (ps / "AC" / "online").write_text("0\n", encoding="utf-8")
            (ps / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
            add_supply("USB-C", "USB", online="1")
            self.assertIs(runner._linux_power_supply_on_battery(ps), False)

            empty = pathlib.Path(tmp) / "missing"
            self.assertIsNone(runner._linux_power_supply_on_battery(empty))
            self.assertEqual(
                runner._linux_power_supply_status(empty), runner.BatteryStatus(None, None, None)
            )

    def test_linux_power_supply_percent_from_energy_and_charge_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ps = pathlib.Path(tmp) / "power_supply"
            bat = ps / "BAT0"
            bat.mkdir(parents=True)
            (bat / "type").write_text("Battery\n", encoding="utf-8")
            (bat / "status").write_text("Discharging\n", encoding="utf-8")
            (bat / "energy_now").write_text("2500\n", encoding="utf-8")
            (bat / "energy_full").write_text("10000\n", encoding="utf-8")
            self.assertEqual(
                runner._linux_power_supply_status(ps), runner.BatteryStatus(True, 25, False)
            )

            (bat / "energy_now").unlink()
            (bat / "energy_full").unlink()
            (bat / "charge_now").write_text("4500\n", encoding="utf-8")
            (bat / "charge_full").write_text("5000\n", encoding="utf-8")
            self.assertEqual(
                runner._linux_power_supply_status(ps), runner.BatteryStatus(True, 90, False)
            )

    def test_check_preflight_battery_threshold_decisions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = pathlib.Path(tmp)
            with mock.patch.object(runner, "disk_free_percent", return_value=50.0):

                def guard(cfg: dict, status: runner.BatteryStatus) -> tuple[bool, str]:
                    with mock.patch.object(runner, "battery_status", return_value=status):
                        return runner.check_preflight_guards(cfg, {}, p)

                # Default threshold is 20: low pauses, high keeps working, 20 is not below.
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(True, 15, False)),
                    (False, "on_battery:15%<20%"),
                )
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(True, 20, False)),
                    (True, ""),
                )
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(True, 80, False)),
                    (True, ""),
                )
                # Custom threshold.
                self.assertEqual(
                    guard(
                        {"pause_on_battery": True, "pause_on_battery_pct": 50},
                        runner.BatteryStatus(True, 40, False),
                    ),
                    (False, "on_battery:40%<50%"),
                )
                self.assertEqual(
                    guard(
                        {"pause_on_battery": True, "pause_on_battery_pct": 50},
                        runner.BatteryStatus(True, 60, False),
                    ),
                    (True, ""),
                )
                # Legacy/explicit any-battery threshold when percent unavailable or disabled.
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(True, None, False)),
                    (False, "on_battery"),
                )
                self.assertEqual(
                    guard(
                        {"pause_on_battery": True, "pause_on_battery_pct": 0},
                        runner.BatteryStatus(True, 90, False),
                    ),
                    (False, "on_battery"),
                )
                # AC and charging never pause.
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(False, 5, False)),
                    (True, ""),
                )
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(False, 5, True)),
                    (True, ""),
                )
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(True, 5, True)),
                    (True, ""),
                )
                # false disables even with a low battery and configured threshold.
                self.assertEqual(
                    guard(
                        {"pause_on_battery": False, "pause_on_battery_pct": 95},
                        runner.BatteryStatus(True, 5, False),
                    ),
                    (True, ""),
                )
                # Unavailable detection never pauses.
                self.assertEqual(
                    guard({"pause_on_battery": True}, runner.BatteryStatus(None, None, None)),
                    (True, ""),
                )
                # guard reason deduplication uses the same "on_battery" key.
                self.assertEqual(
                    runner.guard_reason_key("on_battery:15%<20%"), runner.guard_reason_key("on_battery")
                )

    def test_resolve_battery_guard_config_precedence_and_defaults(self) -> None:
        self.assertEqual(runner.resolve_battery_guard_config({}), (False, 0.0))
        self.assertEqual(
            runner.resolve_battery_guard_config({"pause_on_battery_pct": 50}), (False, 0.0)
        )
        self.assertEqual(
            runner.resolve_battery_guard_config({"pause_on_battery": False, "pause_on_battery_pct": 50}),
            (False, 0.0),
        )
        self.assertEqual(
            runner.resolve_battery_guard_config({"pause_on_battery": True}), (True, 20.0)
        )
        self.assertEqual(
            runner.resolve_battery_guard_config(
                {"pause_on_battery": "true", "pause_on_battery_pct": "35"}
            ),
            (True, 35.0),
        )
        self.assertEqual(
            runner.resolve_battery_guard_config(
                {"pause_on_battery": True, "pause_on_battery_pct": "not-a-number"}
            ),
            (True, 20.0),
        )
        self.assertEqual(
            runner.resolve_battery_guard_config(
                {"pause_on_battery": True, "pause_on_battery_pct": 150}
            ),
            (True, 100.0),
        )
        self.assertEqual(
            runner.resolve_battery_guard_config(
                {"pause_on_battery": True, "pause_on_battery_pct": -5}
            ),
            (True, 0.0),
        )
        # Explicit false wins over a truthy string value on pause_on_battery_pct.
        self.assertEqual(
            runner.resolve_battery_guard_config({"pause_on_battery": "no", "pause_on_battery_pct": 80}),
            (False, 0.0),
        )


class TestPrCiHelpers(unittest.TestCase):
    def setUp(self) -> None:
        orig_logs = runner.LOGS_DIR
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        runner.LOGS_DIR = pathlib.Path(self._tmp.name) / "logs"
        self.addCleanup(lambda: setattr(runner, "LOGS_DIR", orig_logs))
        self.repo = pathlib.Path(self._tmp.name) / "demo-repo"
        self.repo.mkdir()

    def test_resolve_pr_ci_config_defaults_and_precedence(self) -> None:
        defaults = runner.resolve_pr_ci_config({}, {}, {})
        self.assertEqual(
            defaults,
            {"open_pr": False, "wait_for_ci": False, "ci_timeout_sec": 900, "ci_poll_sec": 30},
        )
        glob = {"open_pr": True, "wait_for_ci": True, "ci_timeout_sec": 120, "ci_poll_sec": 5}
        proj = {"open_pr": False, "ci_timeout_sec": 60}
        task = {"open_pr": True, "ci_poll_sec": 2}
        resolved = runner.resolve_pr_ci_config(task, proj, glob)
        self.assertTrue(resolved["open_pr"])  # task wins
        self.assertTrue(resolved["wait_for_ci"])  # inherited from global
        self.assertEqual(resolved["ci_timeout_sec"], 60)  # project wins over global
        self.assertEqual(resolved["ci_poll_sec"], 2)  # task wins

    def test_ensure_pull_request_refuses_same_or_protected_branch(self) -> None:
        with mock.patch.object(runner, "run_cmd") as rc, mock.patch.object(
            runner.shutil, "which", return_value="/usr/bin/gh"
        ):
            ok, msg = runner.ensure_pull_request(self.repo, "staging", "staging", "t", "b")
            self.assertFalse(ok)
            self.assertIn("equals base branch", msg)
            ok2, msg2 = runner.ensure_pull_request(self.repo, "main", "staging", "t", "b")
            self.assertFalse(ok2)
            self.assertIn("protected branch", msg2)
            rc.assert_not_called()

    def test_ensure_pull_request_creates_pr(self) -> None:
        view = subprocess.CompletedProcess([], 1, "", "no pull requests found for branch 'feature'")
        create = subprocess.CompletedProcess([], 0, "https://github.com/o/r/pull/7\n", "")
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", side_effect=[view, create]
        ) as rc:
            ok, url = runner.ensure_pull_request(self.repo, "feature", "staging", "Title", "Body")
        self.assertTrue(ok)
        self.assertEqual(url, "https://github.com/o/r/pull/7")
        self.assertEqual(rc.call_count, 2)
        view_cmd = rc.call_args_list[0].args[0]
        create_cmd = rc.call_args_list[1].args[0]
        self.assertEqual(view_cmd[:3], ["gh", "pr", "view"])
        self.assertEqual(create_cmd[:3], ["gh", "pr", "create"])
        self.assertIn("--base", create_cmd)
        self.assertEqual(create_cmd[create_cmd.index("--base") + 1], "staging")
        self.assertEqual(create_cmd[create_cmd.index("--head") + 1], "feature")

    def test_ensure_pull_request_reuses_existing_pr(self) -> None:
        view = subprocess.CompletedProcess([], 0, "https://github.com/o/r/pull/9\n", "")
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=view
        ) as rc:
            ok, url = runner.ensure_pull_request(self.repo, "feature", "staging", "Title", "Body")
        self.assertTrue(ok)
        self.assertEqual(url, "https://github.com/o/r/pull/9")
        self.assertEqual(rc.call_count, 1)

    def test_ensure_pull_request_missing_or_unauthenticated_gh(self) -> None:
        with mock.patch.object(runner.shutil, "which", return_value=None), mock.patch.object(
            runner, "run_cmd"
        ) as rc:
            ok, msg = runner.ensure_pull_request(self.repo, "feature", "staging", "Title", "Body")
        self.assertFalse(ok)
        self.assertIn("gh CLI not found", msg)
        rc.assert_not_called()

        view = subprocess.CompletedProcess(
            [], 1, "", "To get started with GitHub CLI, please run: gh auth login"
        )
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=view
        ) as rc2:
            ok2, msg2 = runner.ensure_pull_request(self.repo, "feature", "staging", "Title", "Body")
        self.assertFalse(ok2)
        self.assertIn("not authenticated", msg2)
        self.assertEqual(rc2.call_count, 1)

    def test_poll_pr_checks_passed_failed_timeout_unavailable(self) -> None:
        passed = subprocess.CompletedProcess(
            [], 0, json.dumps([{"name": "tests", "state": "SUCCESS", "bucket": "pass"}]), ""
        )
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=passed
        ):
            status, detail = runner.poll_pr_checks(self.repo, "https://github.com/o/r/pull/1", 5, 0)
        self.assertEqual((status, detail), ("passed", ""))

        failed = subprocess.CompletedProcess(
            [],
            1,
            json.dumps(
                [
                    {"name": "lint", "state": "FAILURE", "bucket": "fail"},
                    {"name": "x" * 600, "state": "FAILURE", "bucket": "fail"},
                ]
            ),
            "",
        )
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=failed
        ):
            status2, detail2 = runner.poll_pr_checks(self.repo, "feature", 5, 0)
        self.assertEqual(status2, "failed")
        self.assertIn("lint", detail2)
        self.assertLessEqual(len(detail2), 400)

        pending = subprocess.CompletedProcess(
            [], 0, json.dumps([{"name": "tests", "state": "PENDING", "bucket": "pending"}]), ""
        )
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=pending
        ):
            status3, detail3 = runner.poll_pr_checks(self.repo, "feature", 0, 0)
        self.assertEqual(status3, "timeout")
        self.assertIn("tests", detail3)

        with mock.patch.object(runner.shutil, "which", return_value=None), mock.patch.object(
            runner, "run_cmd"
        ) as rc:
            status4, _ = runner.poll_pr_checks(self.repo, "feature", 5, 0)
        self.assertEqual(status4, "unavailable")
        rc.assert_not_called()

    def test_poll_pr_checks_unauthenticated_is_unavailable(self) -> None:
        view = subprocess.CompletedProcess([], 1, "", "gh auth login required")
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=view
        ):
            status, detail = runner.poll_pr_checks(self.repo, "feature", 5, 0)
        self.assertEqual(status, "unavailable")
        self.assertIn("not authenticated", detail)


class TestRoleModelRouting(unittest.TestCase):
    def _state(self, **day_overrides: object) -> dict:
        state: dict = {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}
        if day_overrides:
            state["daily_usage"][runner.today_str()] = day_overrides
        return state

    def test_pick_models_defaults_and_unset_roles_use_primary_and_fallbacks(self) -> None:
        cfg = {"primary_model": "primary", "fallback_models": ["fb1", "fb2"]}
        state = self._state()
        self.assertEqual(runner.pick_models(cfg, state), ["primary", "fb1", "fb2"])
        for role in ("coder", "reviewer", "orchestrator"):
            self.assertEqual(
                runner.pick_models(cfg, state, role=role), ["primary", "fb1", "fb2"]
            )
            self.assertEqual(
                runner.pick_models(cfg, state, role, {}), ["primary", "fb1", "fb2"]
            )

    def test_pick_models_distinct_role_models_and_fallbacks(self) -> None:
        cfg = {
            "primary_model": "primary",
            "fallback_models": ["global-fb"],
            "coder_model": "coder-m",
            "coder_fallback_models": ["coder-fb"],
            "reviewer_model": "reviewer-m",
            "reviewer_fallback_models": ["reviewer-fb"],
            "orchestrator_model": "orchestrator-m",
        }
        state = self._state()
        self.assertEqual(
            runner.pick_models(cfg, state, role="coder"), ["coder-m", "coder-fb"]
        )
        self.assertEqual(
            runner.pick_models(cfg, state, role="reviewer"),
            ["reviewer-m", "reviewer-fb"],
        )
        self.assertEqual(
            runner.pick_models(cfg, state, role="orchestrator"),
            ["orchestrator-m", "global-fb"],
        )

    def test_pick_models_per_project_override_precedence(self) -> None:
        cfg = {
            "primary_model": "primary",
            "fallback_models": ["global-fb"],
            "coder_model": "global-coder",
            "coder_fallback_models": ["global-coder-fb"],
            "reviewer_model": "global-reviewer",
            "reviewer_fallback_models": ["global-reviewer-fb"],
        }
        proj = {
            "coder_model": "project-coder",
            "coder_fallback_models": ["project-coder-fb"],
            "reviewer_model": "",
            "reviewer_fallback_models": [],
        }
        state = self._state()
        self.assertEqual(
            runner.pick_models(cfg, state, role="coder", proj=proj),
            ["project-coder", "project-coder-fb"],
        )
        self.assertEqual(
            runner.pick_models(cfg, state, role="reviewer", proj=proj),
            ["global-reviewer", "global-reviewer-fb"],
        )
        self.assertEqual(
            runner.pick_models(cfg, state, role="orchestrator", proj=proj),
            ["primary", "global-fb"],
        )

    def test_pick_models_empty_string_overrides_fall_back_cleanly(self) -> None:
        cfg = {
            "primary_model": "primary",
            "fallback_models": ["global-fb"],
            "coder_model": "",
            "reviewer_model": "   ",
            "coder_fallback_models": [],
            "reviewer_fallback_models": "",
        }
        proj = {"coder_model": "", "reviewer_fallback_models": []}
        state = self._state()
        for role in ("coder", "reviewer", "orchestrator"):
            self.assertEqual(
                runner.pick_models(cfg, state, role=role, proj=proj),
                ["primary", "global-fb"],
            )

    def test_pick_models_cooldown_and_daily_cap_apply_to_each_role(self) -> None:
        future = time.time() + 300
        cfg = {
            "primary_model": "primary",
            "fallback_models": ["global-fb", "opencode/global-free"],
            "max_opencode_free_calls_per_day": 2,
            "coder_model": "coder-m",
            "coder_fallback_models": ["coder-cooled", "coder-fb", "opencode/coder-free"],
            "reviewer_model": "reviewer-m",
            "reviewer_fallback_models": ["reviewer-fb", "opencode/reviewer-free"],
            "orchestrator_model": "orch-m",
            "orchestrator_fallback_models": ["orch-cooled", "opencode/orch-free"],
        }
        state = self._state(opencode_free_calls=2)
        state["model_cooldowns"] = {"coder-cooled": future, "orch-cooled": future}
        self.assertEqual(
            runner.pick_models(cfg, state, role="coder"), ["coder-m", "coder-fb"]
        )
        self.assertEqual(
            runner.pick_models(cfg, state, role="reviewer"), ["reviewer-m", "reviewer-fb"]
        )
        self.assertEqual(
            runner.pick_models(cfg, state, role="orchestrator"), ["orch-m"]
        )

        # Below the daily cap, opencode/* role fallbacks are allowed again.
        state_under_cap = self._state(opencode_free_calls=1)
        state_under_cap["model_cooldowns"] = {"coder-cooled": future}
        self.assertEqual(
            runner.pick_models(cfg, state_under_cap, role="coder"),
            ["coder-m", "coder-fb", "opencode/coder-free"],
        )
        self.assertEqual(
            runner.pick_models(cfg, state_under_cap, role="reviewer"),
            ["reviewer-m", "reviewer-fb", "opencode/reviewer-free"],
        )
        self.assertEqual(
            runner.pick_models(cfg, state_under_cap, role="orchestrator"),
            ["orch-m", "orch-cooled", "opencode/orch-free"],
        )

    def test_pick_models_global_opencode_cap_and_active_cooldowns(self) -> None:
        future = time.time() + 600
        past = time.time() - 600
        cfg = {
            "primary_model": "opencode/primary-free",
            "fallback_models": [
                "cooled-active",
                "cooled-expired",
                "bad-cooldown",
                "opencode/free-fb",
                "normal-fb",
            ],
            "max_opencode_free_calls_per_day": 2,
        }
        state = self._state(opencode_free_calls=2)
        state["model_cooldowns"] = {
            "cooled-active": future,
            "cooled-expired": past,
            "bad-cooldown": "nope",
        }
        # Primary stays; capped opencode fallback and active cooldown are filtered.
        self.assertEqual(
            runner.pick_models(cfg, state),
            ["opencode/primary-free", "cooled-expired", "bad-cooldown", "normal-fb"],
        )
        self.assertEqual(state["model_cooldowns"]["cooled-active"], future)

        below_cap = self._state(opencode_free_calls=1)
        below_cap["model_cooldowns"] = {
            "cooled-active": future,
            "cooled-expired": past,
        }
        self.assertEqual(
            runner.pick_models(cfg, below_cap),
            [
                "opencode/primary-free",
                "cooled-expired",
                "bad-cooldown",
                "opencode/free-fb",
                "normal-fb",
            ],
        )

        # Zero cap disables opencode free fallbacks entirely even with no usage.
        cfg_zero = dict(cfg, max_opencode_free_calls_per_day=0)
        self.assertEqual(
            runner.pick_models(cfg_zero, self._state()),
            [
                "opencode/primary-free",
                "cooled-active",
                "cooled-expired",
                "bad-cooldown",
                "normal-fb",
            ],
        )

    def test_invoke_opencode_routes_agents_to_role_models_and_logs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            orig_logs, orig_state, orig_lock = (
                runner.LOGS_DIR,
                runner.STATE_PATH,
                runner.STATE_LOCK_PATH,
            )
            runner.LOGS_DIR = t / "logs"
            runner.LOGS_DIR.mkdir(parents=True, exist_ok=True)
            runner.STATE_PATH = t / "state" / "state.json"
            runner.STATE_LOCK_PATH = t / "state" / "state.lock"
            repo = t / "demo-repo"
            try:
                cfg = {
                    "primary_model": "primary",
                    "fallback_models": ["global-fb"],
                    "coder_model": "coder-m",
                    "reviewer_model": "reviewer-m",
                    "orchestrator_model": "orchestrator-m",
                    "opencode_timeout_sec": 5,
                }
                proj = {"name": "demo", "coder_model": "project-coder-m"}
                fake = subprocess.CompletedProcess([], 0, "ok\n", "")
                cases = [
                    ("ao-coder", "project-coder-m", "role=coder"),
                    ("ao-reviewer", "reviewer-m", "role=reviewer"),
                    ("ao-orchestrator", "orchestrator-m", "role=orchestrator"),
                ]
                for agent, expected_model, role_log in cases:
                    state = {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}
                    with mock.patch.object(runner, "run_cmd", return_value=fake) as run_mock, mock.patch.object(
                        runner, "log"
                    ) as log_mock:
                        ok, _, used_model = runner.invoke_opencode(
                            repo, agent, "prompt", cfg, state, f"label-{agent}", proj=proj
                        )
                    self.assertTrue(ok)
                    self.assertEqual(used_model, expected_model)
                    cmd = run_mock.call_args.args[0]
                    self.assertEqual(cmd[cmd.index("-m") + 1], expected_model)
                    self.assertEqual(cmd[cmd.index("--agent") + 1], agent)
                    logged = " ".join(str(c.args[0]) for c in log_mock.call_args_list)
                    self.assertIn(role_log, logged)
                    self.assertIn(expected_model, logged)
            finally:
                runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = (
                    orig_logs,
                    orig_state,
                    orig_lock,
                )

    def test_invoke_cools_down_primary_role_model_on_429(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            (t / "logs").mkdir(parents=True, exist_ok=True)
            repo = t / "demo-repo"
            cfg = {
                "primary_model": "tokenrouter-primary",
                "fallback_models": ["fb-model"],
                "reviewer_model": "groq-reviewer-m",
                "opencode_timeout_sec": 5,
            }
            state = {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}
            rate_limited = subprocess.CompletedProcess([], 1, "HTTP 429 rate limit exceeded", "")
            ok_proc = subprocess.CompletedProcess([], 0, "ok\n", "")
            with mock.patch.object(runner, "LOGS_DIR", t / "logs"), mock.patch.object(
                runner, "STATE_PATH", t / "state.json"
            ), mock.patch.object(runner, "STATE_LOCK_PATH", t / "state.lock"), mock.patch.object(
                runner, "run_cmd", side_effect=[rate_limited, ok_proc]
            ) as run_mock:
                ok, _, used_model = runner.invoke_opencode(
                    repo, "ao-reviewer", "prompt", cfg, state, "label-reviewer-429"
                )
            self.assertTrue(ok)
            self.assertEqual(used_model, "fb-model")
            self.assertEqual(run_mock.call_count, 2)
            self.assertGreater(state["model_cooldowns"]["groq-reviewer-m"], time.time())

    def test_pick_models_skips_cooled_primary_when_healthy_fallbacks_exist(self) -> None:
        cfg = {"primary_model": "m-primary", "fallback_models": ["m-fb1", "m-fb2"]}
        state = {
            "projects": {},
            "daily_usage": {},
            "model_cooldowns": {"m-primary": time.time() + 600},
        }
        self.assertEqual(runner.pick_models(cfg, state), ["m-fb1", "m-fb2"])
        # With no healthy alternative the chain is empty so invoke_opencode()
        # waits for the cooldown instead of calling the cooling primary.
        only_primary = {"primary_model": "m-primary", "fallback_models": []}
        self.assertEqual(runner.pick_models(only_primary, state), [])

    def test_pick_models_quota_exhausted_primary_in_both_maps_not_reinserted(self) -> None:
        cfg = {
            "primary_model": "m-primary",
            "fallback_models": ["m-fb1", "m-fb2"],
        }
        future = time.time() + 600
        state = {
            "projects": {},
            "daily_usage": {},
            "model_cooldowns": {"m-primary": future},
            "model_quota_cooldowns": {"m-primary": future},
        }
        # Quota-exhausted primary must be skipped entirely, and the 429 reorder
        # must not drop m-fb1 or re-append the removed primary.
        self.assertEqual(runner.pick_models(cfg, state), ["m-fb1", "m-fb2"])

    def test_invoke_waits_for_cooldown_then_retries_chain(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            (t / "logs").mkdir(parents=True, exist_ok=True)
            repo = t / "demo-repo"
            cfg = {
                "primary_model": "m-primary",
                "fallback_models": ["m-fb"],
                "opencode_timeout_sec": 5,
                "rate_limit_retries": 2,
                "rate_limit_wait_max_sec": 900,
                "fallback_cooldown_sec": 300,
            }
            state = {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}
            rate_limited = subprocess.CompletedProcess([], 1, "HTTP 429 rate limit exceeded", "")
            ok_proc = subprocess.CompletedProcess([], 0, "ok\n", "")
            waits: list[float] = []

            def expire_cooldowns(seconds: float) -> bool:
                waits.append(seconds)
                # Simulate the cooldown window elapsing while we sleep.
                for key in list(state.get("model_cooldowns", {})):
                    state["model_cooldowns"][key] = 0
                return False

            with mock.patch.object(runner, "LOGS_DIR", t / "logs"), mock.patch.object(
                runner, "STATE_PATH", t / "state.json"
            ), mock.patch.object(runner, "STATE_LOCK_PATH", t / "state.lock"), mock.patch.object(
                runner, "run_cmd", side_effect=[rate_limited, rate_limited, ok_proc]
            ) as run_mock, mock.patch.object(
                runner, "sleep_or_stop", side_effect=expire_cooldowns
            ), mock.patch.object(runner, "check_proxy_health", return_value=None):
                ok, _, used_model = runner.invoke_opencode(
                    repo, "ao-coder", "prompt", cfg, state, "label-wait-retry"
                )
            self.assertTrue(ok)
            self.assertEqual(used_model, "m-primary")
            self.assertEqual(run_mock.call_count, 3)
            self.assertEqual(len(waits), 1)
            waited = waits[0]
            self.assertGreater(waited, 0)
            self.assertLessEqual(waited, 301)  # cooldown timestamps round to 0.1s

    def test_invoke_no_wait_retry_when_failure_not_rate_limited(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            (t / "logs").mkdir(parents=True, exist_ok=True)
            repo = t / "demo-repo"
            cfg = {
                "primary_model": "m-primary",
                "fallback_models": ["m-fb"],
                "opencode_timeout_sec": 5,
                "rate_limit_retries": 2,
                "rate_limit_wait_max_sec": 900,
            }
            state = {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}
            boom = subprocess.CompletedProcess([], 1, "boom: syntax error", "")
            with mock.patch.object(runner, "LOGS_DIR", t / "logs"), mock.patch.object(
                runner, "STATE_PATH", t / "state.json"
            ), mock.patch.object(runner, "STATE_LOCK_PATH", t / "state.lock"), mock.patch.object(
                runner, "run_cmd", return_value=boom
            ) as run_mock, mock.patch.object(runner, "sleep_or_stop", return_value=False) as sleep_mock:
                ok, _, _used = runner.invoke_opencode(
                    repo, "ao-coder", "prompt", cfg, state, "label-no-wait"
                )
            self.assertFalse(ok)
            self.assertEqual(run_mock.call_count, 2)
            sleep_mock.assert_not_called()

    def test_pick_models_architecture_tier_restricts_to_allowlist(self) -> None:
        cfg = {
            "primary_model": "tokenrouter-local/deepseek/deepseek-v4.1-flash-1214-free",
            "fallback_models": [
                "opencode/deepseek-v4.1-flash-free",
                "groq-local/openai/gpt-oss-120b",
                "openrouter-local/nvidia/nemotron-3.5-lightning:free",
                "openrouter-local/~recursive/flint-latest:free",
            ],
            "architecture_tier_models": [
                "tokenrouter-local/deepseek/deepseek-v4.1-flash-1214-free",
                "groq-local/openai/gpt-oss-120b",
                "opencode/deepseek-v4.1-flash-free",
            ],
        }
        state = {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}
        picked = runner.pick_models(cfg, state, tier="architecture")
        self.assertEqual(
            picked,
            [
                "tokenrouter-local/deepseek/deepseek-v4.1-flash-1214-free",
                "opencode/deepseek-v4.1-flash-free",
                "groq-local/openai/gpt-oss-120b",
            ],
        )
        # Small/unset tiers keep the full chain (small models included).
        small_picked = runner.pick_models(cfg, state, tier="small")
        self.assertIn("openrouter-local/nvidia/nemotron-3.5-lightning:free", small_picked)
        self.assertIn("openrouter-local/~recursive/flint-latest:free", small_picked)

    def test_pick_models_architecture_tier_empty_when_all_cooled(self) -> None:
        cfg = {
            "primary_model": "m-primary",
            "fallback_models": ["m-small"],
            "architecture_tier_models": ["m-primary", "m-arch"],
        }
        future = time.time() + 600
        state = {
            "projects": {},
            "daily_usage": {},
            "model_cooldowns": {"m-primary": future, "m-arch": future},
        }
        self.assertEqual(runner.pick_models(cfg, state, tier="architecture"), [])

    def test_invoke_architecture_tier_waits_without_calling_models_when_all_cooled(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            (t / "logs").mkdir(parents=True, exist_ok=True)
            repo = t / "demo-repo"
            cfg = {
                "primary_model": "m-primary",
                "fallback_models": ["m-small"],
                "architecture_tier_models": ["m-primary", "m-arch"],
                "opencode_timeout_sec": 5,
                "rate_limit_retries": 1,
                "rate_limit_wait_max_sec": 900,
                "fallback_cooldown_sec": 300,
            }
            future = time.time() + 120
            state = {
                "projects": {},
                "daily_usage": {},
                "model_cooldowns": {"m-primary": future, "m-arch": future},
            }
            ok_proc = subprocess.CompletedProcess([], 0, "ok\n", "")
            with mock.patch.object(runner, "LOGS_DIR", t / "logs"), mock.patch.object(
                runner, "STATE_PATH", t / "state.json"
            ), mock.patch.object(runner, "STATE_LOCK_PATH", t / "state.lock"), mock.patch.object(
                runner, "run_cmd", return_value=ok_proc
            ) as run_mock, mock.patch.object(runner, "sleep_or_stop", return_value=False) as sleep_mock:
                ok, out, _used = runner.invoke_opencode(
                    repo,
                    "ao-coder",
                    "prompt",
                    cfg,
                    state,
                    "label-arch-pause",
                    tier="architecture",
                )
            self.assertFalse(ok)
            self.assertEqual(run_mock.call_count, 0)  # small model never invoked
            sleep_mock.assert_called_once()
            self.assertLessEqual(sleep_mock.call_args.args[0], 121)
            self.assertIn("429", out)


class TestProxyCooldownSync(unittest.TestCase):
    def setUp(self) -> None:
        runner._reset_proxy_health_cache()
        self.addCleanup(runner._reset_proxy_health_cache)
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo = self.tmp / "demo-repo"
        (self.tmp / "logs").mkdir(parents=True, exist_ok=True)
        self._orig = (runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH)
        runner.LOGS_DIR = self.tmp / "logs"
        runner.STATE_PATH = self.tmp / "state" / "state.json"
        runner.STATE_LOCK_PATH = self.tmp / "state" / "state.lock"
        self.addCleanup(self._restore_paths)

    def _restore_paths(self) -> None:
        runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = self._orig

    def _state(self) -> dict:
        return {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}

    def test_sync_merges_active_proxy_model_cooldowns(self) -> None:
        primary = "openrouter-local/nvidia/nemotron-3.5-lightning:free"
        fallback = "groq-local/openai/gpt-oss-120b"
        cfg = {
            "primary_model": primary,
            "fallback_models": [fallback],
            "proxy_url": "http://proxy.test",
        }
        health = {
            "ok": True,
            "providers": {
                "openrouter": {
                    "model_cooldowns": {"nvidia/nemotron-3.5-lightning:free": 120.0},
                    "keys": [],
                },
                "groq": {"model_cooldowns": {}, "keys": [{"cooldown_remaining_sec": 0.0}]},
            },
        }
        state = self._state()
        before = time.time()
        with mock.patch.object(
            runner, "check_proxy_health", return_value=health
        ) as health_mock:
            merged = runner.sync_proxy_model_cooldowns(cfg, state)
        health_mock.assert_called_once()
        self.assertEqual(list(merged), [primary])
        deadline = state["model_cooldowns"][primary]
        self.assertGreaterEqual(deadline, before + 118)
        self.assertLessEqual(deadline, time.time() + 122)
        # The cooled proxy primary is skipped in favor of the healthy fallback.
        self.assertEqual(runner.pick_models(cfg, state), [fallback])

    def test_sync_treats_all_keys_cooling_as_provider_wide_cooldown(self) -> None:
        model = "groq-local/openai/gpt-oss-120b"
        cfg = {
            "primary_model": model,
            "fallback_models": [],
            "proxy_url": "http://keys.test",
            "proxy_health_cache_sec": 0,
        }
        all_cooling = {
            "providers": {
                "groq": {
                    "model_cooldowns": {},
                    "keys": [
                        {"cooldown_remaining_sec": 45.0},
                        {"cooldown_remaining_sec": 30.0},
                    ],
                }
            }
        }
        state = self._state()
        before = time.time()
        with mock.patch.object(runner, "check_proxy_health", return_value=all_cooling):
            runner.sync_proxy_model_cooldowns(cfg, state)
        self.assertGreaterEqual(state["model_cooldowns"][model], before + 28)
        self.assertEqual(runner.pick_models(cfg, state), [])

        # One healthy key means the pool can serve the provider again.
        one_ready = {
            "providers": {
                "groq": {
                    "model_cooldowns": {},
                    "keys": [
                        {"cooldown_remaining_sec": 45.0},
                        {"cooldown_remaining_sec": 0.0},
                    ],
                }
            }
        }
        with mock.patch.object(runner, "check_proxy_health", return_value=one_ready):
            runner.sync_proxy_model_cooldowns(cfg, state)
        self.assertNotIn(model, state["model_cooldowns"])
        self.assertEqual(runner.pick_models(cfg, state), [model])

    def test_fresh_health_clears_proxy_cooldown_but_keeps_longer_runner_one(self) -> None:
        model = "tokenrouter-local/m-primary"
        cfg = {
            "primary_model": model,
            "fallback_models": ["tokenrouter-local/m-fb"],
            "proxy_url": "http://stale.test",
            "proxy_health_cache_sec": 0,
        }
        cooled = {
            "providers": {
                "tokenrouter": {
                    "model_cooldowns": {"m-primary": 100.0},
                    "keys": [],
                }
            }
        }
        healthy = {
            "providers": {
                "tokenrouter": {"model_cooldowns": {}, "keys": []}
            }
        }
        state = self._state()
        with mock.patch.object(runner, "check_proxy_health", return_value=cooled):
            runner.sync_proxy_model_cooldowns(cfg, state)
        self.assertIn(model, state["model_cooldowns"])

        # A fresh /health snapshot without the model clears the proxy-sourced
        # cooldown so a healthy model is not throttled by stale data.
        with mock.patch.object(runner, "check_proxy_health", return_value=healthy):
            runner.sync_proxy_model_cooldowns(cfg, state)
        self.assertNotIn(model, state["model_cooldowns"])
        self.assertEqual(runner.pick_models(cfg, state)[0], model)

        # A runner-recorded cooldown extending beyond the proxy deadline wins.
        state = self._state()
        with mock.patch.object(runner, "check_proxy_health", return_value=cooled):
            runner.sync_proxy_model_cooldowns(cfg, state)
        shorter_marker = state["_proxy_model_cooldowns"][model]
        state["model_cooldowns"][model] = max(
            shorter_marker, time.time() + 900
        )
        with mock.patch.object(runner, "check_proxy_health", return_value=healthy):
            runner.sync_proxy_model_cooldowns(cfg, state)
        self.assertGreater(state["model_cooldowns"][model], time.time() + 800)

    def test_health_cache_shares_fetch_and_ages_deadline(self) -> None:
        model = "tokenrouter-local/m-primary"
        cfg = {
            "primary_model": model,
            "fallback_models": [],
            "proxy_url": "http://cache.test",
        }
        health = {
            "providers": {
                "tokenrouter": {
                    "model_cooldowns": {"m-primary": 120.0},
                    "keys": [],
                }
            }
        }
        state = self._state()
        before = time.time()
        with mock.patch.object(
            runner, "check_proxy_health", return_value=health
        ) as health_mock:
            runner.sync_proxy_model_cooldowns(cfg, state)
            first_deadline = state["model_cooldowns"][model]
            runner.sync_proxy_model_cooldowns(cfg, state)
            second_deadline = state["model_cooldowns"][model]
        # Cached snapshot served both calls without re-fetching or extending.
        health_mock.assert_called_once()
        self.assertGreaterEqual(first_deadline, before + 118)
        self.assertLessEqual(second_deadline, first_deadline + 0.2)

        # Cache can be disabled when callers need a fresh fetch each time.
        runner._reset_proxy_health_cache()
        cfg_fresh = dict(cfg, proxy_health_cache_sec=0)
        with mock.patch.object(
            runner, "check_proxy_health", return_value=health
        ) as fresh_mock:
            runner.sync_proxy_model_cooldowns(cfg_fresh, self._state())
            runner.sync_proxy_model_cooldowns(cfg_fresh, self._state())
        self.assertEqual(fresh_mock.call_count, 2)

    def test_proxy_unavailability_falls_back_to_runner_state(self) -> None:
        primary = "tokenrouter-local/m-primary"
        cfg = {
            "primary_model": primary,
            "fallback_models": ["tokenrouter-local/m-fb"],
            "opencode_timeout_sec": 5,
            "proxy_url": "http://unavailable.test",
        }
        state = self._state()
        ok_proc = subprocess.CompletedProcess([], 0, "ok\n", "")
        with mock.patch.object(
            runner, "check_proxy_health", return_value=None
        ), mock.patch.object(runner, "run_cmd", return_value=ok_proc) as run_mock:
            ok, _, used_model = runner.invoke_opencode(
                self.repo, "ao-coder", "prompt", cfg, state, "label-proxy-down"
            )
        self.assertTrue(ok)
        self.assertEqual(used_model, primary)
        self.assertEqual(run_mock.call_count, 1)
        self.assertNotIn(primary, state["model_cooldowns"])

    def test_check_proxy_health_returns_none_on_timeout(self) -> None:
        with mock.patch.object(
            runner.urllib.request, "urlopen", side_effect=TimeoutError("timed out")
        ):
            self.assertIsNone(
                runner.check_proxy_health("http://127.0.0.1:1", timeout=0.05)
            )

    def test_parallel_workers_avoid_proxy_cooled_primary(self) -> None:
        primary = "tokenrouter-local/m-primary"
        fallback = "tokenrouter-local/m-fb"
        cfg = {
            "primary_model": primary,
            "fallback_models": [fallback],
            "opencode_timeout_sec": 5,
            "proxy_url": "http://parallel.test",
        }
        health = {
            "providers": {
                "tokenrouter": {
                    "model_cooldowns": {"m-primary": 300.0},
                    "keys": [],
                }
            }
        }
        state = self._state()
        invoked: list[str] = []
        invoked_lock = threading.Lock()
        ok_proc = subprocess.CompletedProcess([], 0, "ok\n", "")
        barrier = threading.Barrier(3)
        results: dict[int, tuple[bool, str]] = {}

        def fake_run(cmd: list[str], *args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
            with invoked_lock:
                invoked.append(cmd[cmd.index("-m") + 1])
            return ok_proc

        def worker(index: int) -> None:
            barrier.wait(timeout=5)
            ok, _, model = runner.invoke_opencode(
                self.repo, "ao-coder", "prompt", cfg, state, f"parallel-{index}"
            )
            results[index] = (ok, model)

        with mock.patch.object(
            runner, "check_proxy_health", return_value=health
        ) as health_mock, mock.patch.object(runner, "run_cmd", side_effect=fake_run):
            threads = [threading.Thread(target=worker, args=(i,)) for i in range(3)]
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(timeout=15)
        for thread in threads:
            self.assertFalse(thread.is_alive())
        self.assertEqual(len(results), 3)
        for ok, model in results.values():
            self.assertTrue(ok)
            self.assertEqual(model, fallback)
        self.assertEqual(invoked, [fallback, fallback, fallback])
        health_mock.assert_called_once()
        self.assertGreater(state["model_cooldowns"][primary], time.time())


class TestRunnerProjectCycle(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo = self.tmp / "demo-repo"
        _init_repo(self.repo)
        self.queues = self.tmp / "queues"
        self.queues.mkdir()
        self.queue_path = self.queues / "demo.json"
        state_path = self.tmp / "state" / "state.json"
        state_path.parent.mkdir()
        self.orig = (
            runner.LOGS_DIR,
            runner.STATE_PATH,
            runner.STATE_LOCK_PATH,
            runner.HISTORY_PATH,
        )
        runner.LOGS_DIR = self.tmp / "logs"
        runner.STATE_PATH = state_path
        runner.STATE_LOCK_PATH = state_path.with_name("state.lock")
        runner.HISTORY_PATH = state_path.with_name("history.jsonl")
        runner._LAST_LOGGED_SKIP.clear()

    def tearDown(self) -> None:
        runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH, runner.HISTORY_PATH = self.orig
        runner._LAST_LOGGED_SKIP.clear()

    def _write_queue(self, items: list[dict[str, object]]) -> None:
        self.queue_path.write_text(json.dumps(items), encoding="utf-8")

    def _proj(self, **overrides: object) -> dict[str, object]:
        proj: dict[str, object] = {
            "name": "demo",
            "path": str(self.repo),
            "branch": "staging",
            "test_cmd": "true",
        }
        proj.update(overrides)
        return proj

    def _cfg(self, **overrides: object) -> dict[str, object]:
        cfg: dict[str, object] = {
            "queues_dir": str(self.queues),
            "queue_only": True,
            "max_review_rounds": 1,
        }
        cfg.update(overrides)
        return cfg

    def _state(self) -> dict[str, object]:
        return {"projects": {}, "daily_usage": {}, "idle_notified": False}

    def _run_cmd_patch(
        self,
        *,
        test_codes: list[int] | None = None,
        guard_results: list[tuple[int, str] | BaseException] | None = None,
    ) -> mock.Mock:
        orig_run_cmd = runner.run_cmd
        test_codes = list(test_codes or [0])
        guard_results = list(guard_results or [(0, "")])

        def fake_run_cmd(
            cmd: list[str] | str,
            cwd: pathlib.Path,
            timeout: int,
            shell: bool = False,
            **kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            if isinstance(cmd, str):
                rc = test_codes.pop(0) if len(test_codes) > 1 else test_codes[0]
                return subprocess.CompletedProcess([cmd], rc, f"test rc={rc}\n", "")
            if cmd and str(cmd[0]) == str(runner.GIT_GUARD):
                entry = guard_results.pop(0) if len(guard_results) > 1 else guard_results[0]
                if isinstance(entry, BaseException):
                    raise entry
                rc, out = entry
                return subprocess.CompletedProcess(cmd, rc, out, "")
            return orig_run_cmd(cmd, cwd, timeout, shell=shell, **kwargs)

        return mock.patch.object(runner, "run_cmd", side_effect=fake_run_cmd)

    def _git(self, *args: str) -> str:
        return subprocess.run(
            ["git", *args],
            cwd=self.repo,
            check=True,
            capture_output=True,
            text=True,
        ).stdout

    def _commit_task_change(self, filename: str, message: str) -> str:
        (self.repo / filename).write_text("task change\n", encoding="utf-8")
        self._git("add", "-A")
        self._git("commit", "-m", message)
        return runner.git_head(self.repo)

    def _guard_sequence_patch(
        self,
        *,
        initial_rc: int,
        retry_rc: int,
        retry_error: str,
        commit_file: str = "feature.txt",
        commit_message: str = "feat: push retry",
    ):
        """Mock GIT_GUARD: create a real local commit then return structured rc/rc."""
        orig_run_cmd = runner.run_cmd
        record: dict[str, object] = {
            "guard_calls": [],
            "internal_cmd": None,
            "initial_commit": "",
        }

        def fake_run_cmd(
            cmd: list[str] | str,
            cwd: pathlib.Path,
            timeout: int,
            shell: bool = False,
            **kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            if isinstance(cmd, str):
                return subprocess.CompletedProcess([cmd], 0, "ok\n", "")
            if cmd and str(cmd[0]) == str(runner.GIT_GUARD):
                record["guard_calls"].append(list(cmd))
                if "--push-only" in cmd:
                    if retry_rc == 0:
                        return subprocess.CompletedProcess(cmd, 0, "pushed\n", "")
                    status = (
                        "rebase_conflict"
                        if retry_rc == runner.GIT_GUARD_REBASE_CONFLICT_EXIT
                        else "push_pending"
                    )
                    payload = {
                        "status": status,
                        "branch": cmd[-1],
                        "commit": record["initial_commit"],
                        "error": retry_error,
                    }
                    out = (
                        "[git-guard] ERROR: simulated retry failure\n"
                        f"[git-guard] RESULT: {json.dumps(payload)}\n"
                    )
                    return subprocess.CompletedProcess(cmd, retry_rc, out, "")
                record["internal_cmd"] = list(cmd)
                sha = self._commit_task_change(commit_file, commit_message)
                record["initial_commit"] = sha
                status = (
                    "rebase_conflict"
                    if initial_rc == runner.GIT_GUARD_REBASE_CONFLICT_EXIT
                    else "push_pending"
                )
                payload = {
                    "status": status,
                    "branch": cmd[-1],
                    "commit": sha,
                    "error": "fatal: unable to access origin",
                }
                out = (
                    "[git-guard] ERROR: simulated post-commit failure\n"
                    f"[git-guard] RESULT: {json.dumps(payload)}\n"
                )
                return subprocess.CompletedProcess(cmd, initial_rc, out, "")
            return orig_run_cmd(cmd, cwd, timeout, shell=shell, **kwargs)

        return mock.patch.object(runner, "run_cmd", side_effect=fake_run_cmd), record

    def test_git_guard_hook_failures_retry_with_sanitized_output(self) -> None:
        hook_cases = [
            (
                "ruff-format",
                "\x1b[31mruff-format\x1b[0m would reformat runner.py\n" + "x" * 2000,
            ),
            (
                "prettier",
                "\x1b[33m[prettier]\x1b[0m src/app.ts needs formatting\n" + "y" * 2000,
            ),
            (
                "build error",
                "\x1b[1mbuild failed\x1b[0m: npm run build exited 1\n" + "z" * 2000,
            ),
        ]
        for label, hook_output in hook_cases:
            with self.subTest(hook=label):
                if self.queue_path.exists():
                    self.queue_path.unlink()
                self._write_queue([{"task_id": "hook-task", "title": "Hook Task"}])
                log_path = self.tmp / "logs" / "runner.log"
                if log_path.exists():
                    log_path.unlink()
                state = self._state()
                cfg = self._cfg(max_review_rounds=2)
                approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: hook fix"})
                invoke = mock.Mock(
                    side_effect=[
                        (True, "", "model"),
                        (True, approved, "model"),
                        (True, "", "model"),
                        (True, approved, "model"),
                    ]
                )
                with (
                    self._run_cmd_patch(guard_results=[(1, hook_output), (0, "pushed")]),
                    mock.patch.object(runner, "invoke_opencode", invoke),
                ):
                    outcome = runner.run_project_cycle(
                        self._proj(), cfg, state, False, False, True
                    )
                self.assertEqual(outcome, "done")
                self.assertEqual(invoke.call_count, 4)
                rework_prompt = invoke.call_args_list[2].args[2]
                self.assertIn("PREVIOUS REVIEW / TEST ISSUES TO FIX", rework_prompt)
                if "ruff" in hook_output:
                    self.assertIn("ruff-format", rework_prompt)
                elif "prettier" in hook_output:
                    self.assertIn("prettier", rework_prompt)
                else:
                    self.assertIn("build failed", rework_prompt)
                self.assertNotIn("\x1b", rework_prompt)
                self.assertNotIn("x" * 1000, rework_prompt)
                self.assertNotIn("y" * 1000, rework_prompt)
                self.assertNotIn("z" * 1000, rework_prompt)
                log_text = log_path.read_text(encoding="utf-8")
                self.assertNotIn("\x1b", log_text)
                self.assertIn("retrying after git-guard hook failure on round 1/2", log_text)
                self.assertIn("(truncated)", log_text)
                self.assertEqual(state["projects"]["demo"]["last_status"], "pushed:hook-task")
                queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
                self.assertEqual(queued[0]["status"], "done")

    def test_git_guard_timeout_blocks_cleanly_with_configurable_timeout(self) -> None:
        self._write_queue([{"task_id": "timeout-task", "title": "Timeout Task"}])
        state = self._state()
        cfg = self._cfg(max_review_rounds=3, git_guard_timeout_sec=7)
        seen_guard_timeouts: list[int] = []
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: timeout"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        orig_run_cmd = runner.run_cmd

        def fake_run_cmd(
            cmd: list[str] | str,
            cwd: pathlib.Path,
            timeout: int,
            shell: bool = False,
            **kwargs: object,
        ) -> subprocess.CompletedProcess[str]:
            if isinstance(cmd, str):
                return subprocess.CompletedProcess([cmd], 0, "ok\n", "")
            if cmd and str(cmd[0]) == str(runner.GIT_GUARD):
                seen_guard_timeouts.append(timeout)
                raise subprocess.TimeoutExpired(cmd, timeout)
            return orig_run_cmd(cmd, cwd, timeout, shell=shell, **kwargs)

        with (
            mock.patch.object(runner, "run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            outcome = runner.run_project_cycle(self._proj(), cfg, state, False, False, True)
        self.assertEqual(outcome, "blocked")
        self.assertEqual(seen_guard_timeouts, [7])
        self.assertEqual(invoke.call_count, 2)  # timeout is blocking, not a coder retry
        pstate = state["projects"]["demo"]
        self.assertEqual(pstate["last_status"], "git_push_failed:timeout-task")
        self.assertIsNone(pstate["active_task"])
        blocked = pstate["blocked"][0]
        self.assertEqual(blocked["task_id"], "timeout-task")
        self.assertEqual(blocked["last_error"], "git_push_failed")
        self.assertEqual(blocked["guard_failure"], "timeout")
        self.assertIn("timed out after 7s", blocked["issues"][0])
        self.assertIs(blocked["pushed"], False)
        self.assertEqual(blocked["round"], 1)
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["last_error"], "git_push_failed")
        self.assertEqual(queued[0]["guard_failure"], "timeout")
        self.assertIn("timed out after 7s", queued[0]["issues"][0])
        self.assertIs(queued[0]["pushed"], False)
        self.assertFalse(runner.git_is_dirty(self.repo))

    def test_git_guard_oserror_blocks_cleanly(self) -> None:
        self._write_queue([{"task_id": "oserror-task", "title": "OSError Task"}])
        state = self._state()
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: oserror"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        with (
            self._run_cmd_patch(guard_results=[OSError("spawn failed")]),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(max_review_rounds=2), state, False, False, True
            )
        self.assertEqual(outcome, "blocked")
        pstate = state["projects"]["demo"]
        self.assertEqual(pstate["last_status"], "git_push_failed:oserror-task")
        self.assertIsNone(pstate["active_task"])
        blocked = pstate["blocked"][0]
        self.assertEqual(blocked["guard_failure"], "os_error")
        self.assertIn("failed to launch", blocked["issues"][0])
        self.assertIn("spawn failed", blocked["issues"][0])
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["guard_failure"], "os_error")

    def test_git_guard_last_round_hook_failure_blocks_with_details(self) -> None:
        self._write_queue([{"task_id": "last-round", "title": "Last Round"}])
        state = self._state()
        cfg = self._cfg(max_review_rounds=2)
        hook_output = "\x1b[31mruff-format\x1b[0m would reformat runner.py\n" + "q" * 2000
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: last round"})
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, approved, "model"),
                (True, "", "model"),
                (True, approved, "model"),
            ]
        )
        with (
            self._run_cmd_patch(guard_results=[(1, hook_output), (1, hook_output)]),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            outcome = runner.run_project_cycle(self._proj(), cfg, state, False, False, True)
        self.assertEqual(outcome, "blocked")
        self.assertEqual(invoke.call_count, 4)
        pstate = state["projects"]["demo"]
        self.assertEqual(pstate["last_status"], "git_push_failed:last-round")
        self.assertIsNone(pstate["active_task"])
        blocked = pstate["blocked"][0]
        self.assertEqual(blocked["task_id"], "last-round")
        self.assertEqual(blocked["last_error"], "git_push_failed")
        self.assertEqual(blocked["guard_failure"], "hook_failure")
        self.assertEqual(blocked["round"], 2)
        self.assertIs(blocked["pushed"], False)
        self.assertEqual(blocked["commit_msg"], "feat: last round")
        self.assertTrue(blocked["issues"][0].startswith("Hook failed (rc=1):"))
        self.assertIn("ruff-format", blocked["issues"][0])
        self.assertNotIn("\x1b", blocked["issues"][0])
        self.assertNotIn("q" * 1000, blocked["issues"][0])
        self.assertIn("(truncated)", blocked["guard_output"])
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["last_error"], "git_push_failed")
        self.assertEqual(queued[0]["guard_failure"], "hook_failure")
        self.assertEqual(queued[0]["round"], 2)
        self.assertTrue(queued[0]["issues"][0].startswith("Hook failed (rc=1):"))
        self.assertNotIn("\x1b", queued[0]["issues"][0])

    def test_git_guard_hard_refusals_block_even_with_rounds_remaining(self) -> None:
        cases = [
            ("wrong_branch", "[git-guard] REFUSING PUSH: branch is 'feature', expected 'staging'"),
            ("missing_remote", "[git-guard] REFUSING PUSH: no 'origin' remote configured"),
            (
                "sensitive_files",
                "[git-guard] REFUSING COMMIT: sensitive or local-tool files detected:\n.env\n",
            ),
            ("secret_token", "[git-guard] REFUSING COMMIT: potential secret token detected in staged diff"),
            ("rebase_conflict", "[git-guard] ERROR: rebase conflict against origin/staging; commit kept locally"),
        ]
        for label, guard_output in cases:
            with self.subTest(refusal=label):
                if self.queue_path.exists():
                    self.queue_path.unlink()
                self._write_queue([{"task_id": "guard-task", "title": "Guard Task"}])
                state = self._state()
                approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: guard"})
                invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
                with (
                    self._run_cmd_patch(guard_results=[(1, guard_output)]),
                    mock.patch.object(runner, "invoke_opencode", invoke),
                ):
                    outcome = runner.run_project_cycle(
                        self._proj(), self._cfg(max_review_rounds=3), state, False, False, True
                    )
                self.assertEqual(outcome, "blocked")
                self.assertEqual(invoke.call_count, 2)
                blocked = state["projects"]["demo"]["blocked"][0]
                self.assertEqual(blocked["guard_failure"], "hard_refusal")
                self.assertTrue(blocked["issues"][0].startswith("Guard refused (rc=1):"))
                self.assertIn(guard_output.splitlines()[0].replace("[git-guard] ", ""), blocked["issues"][0])
                self.assertEqual(
                    blocked["issues"][0],
                    f"Guard refused (rc=1): {runner.format_git_guard_output(guard_output)}",
                )
                queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
                self.assertEqual(queued[0]["status"], "blocked")
                self.assertEqual(queued[0]["guard_failure"], "hard_refusal")

    def test_cycle_dry_run_and_skip_preconditions(self) -> None:
        state = self._state()
        cfg = self._cfg()
        missing = self._proj(name="missing", path=str(self.tmp / "nope"))
        with mock.patch.object(runner, "log") as log_mock:
            self.assertEqual(
                runner.run_project_cycle(missing, cfg, state, True, True, False), "skip"
            )
            self.assertIn("SKIP: path does not exist", log_mock.call_args.args[0])

        wrong = self._proj(branch="main")
        with mock.patch.object(runner, "log") as log_mock:
            self.assertEqual(
                runner.run_project_cycle(wrong, cfg, state, False, True, False), "skip"
            )
            self.assertIn("SKIP: on branch 'staging'", log_mock.call_args.args[0])
            self.assertEqual(
                runner.run_project_cycle(wrong, cfg, state, True, True, False), "skip"
            )

        dirty_repo = self.tmp / "dirty-repo"
        _init_repo(dirty_repo)
        (dirty_repo / "base.txt").write_text("dirty\n", encoding="utf-8")
        dirty_proj = self._proj(name="dirty", path=str(dirty_repo))
        with mock.patch.object(runner, "log") as log_mock:
            self.assertEqual(
                runner.run_project_cycle(dirty_proj, cfg, state, True, True, False), "skip"
            )
            self.assertIn("SKIP: working tree is dirty", log_mock.call_args.args[0])

        self._write_queue([{"task_id": "queued", "title": "Queued", "branch": "feature"}])
        with mock.patch.object(runner, "log") as log_mock:
            self.assertEqual(
                runner.run_project_cycle(self._proj(), cfg, state, True, True, False),
                "dry_run",
            )
            self.assertIn("DRY RUN OK", log_mock.call_args.args[0])
            self.assertIn("FIFO queue 'queued'", log_mock.call_args.args[0])

        self._write_queue([])
        with mock.patch.object(runner, "log") as log_mock:
            self.assertEqual(
                runner.run_project_cycle(self._proj(), cfg, state, True, True, False),
                "dry_run",
            )
            self.assertIn("IDLE (queue-only mode", log_mock.call_args.args[0])

        with (
            mock.patch.object(
                runner, "should_skip_idle_orchestrator", return_value=(True, "idle skip")
            ),
            mock.patch.object(runner, "log") as log_mock,
        ):
            self.assertEqual(
                runner.run_project_cycle(
                    self._proj(), self._cfg(queue_only=False), state, True, True, False
                ),
                "dry_run",
            )
            self.assertIn("IDLE (idle skip)", log_mock.call_args.args[0])

    def test_queue_only_idle_and_orchestrator_fallback_paths(self) -> None:
        state = self._state()
        proj = self._proj(test_cmd="")
        cfg = self._cfg()
        self.assertEqual(
            runner.run_project_cycle(proj, cfg, state, False, True, True), "idle"
        )
        self.assertEqual(state["projects"]["demo"]["last_status"], "idle_queue_empty")

        task_plan = {
            "task_id": "from-orchestrator",
            "title": "From orchestrator",
            "instructions": "Do it",
            "acceptance_criteria": "accept",
            "files_to_check": ["a.py", "b.py"],
        }
        ask = mock.Mock(
            side_effect=[
                (False, None),
                (True, None),
                (True, {"action": "NONE", "reason": "nothing left"}),
                (True, task_plan),
            ]
        )
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, '{"verdict":"APPROVED"}', "model"),
            ]
        )
        cfg_fallback = self._cfg(queue_only=False)
        with (
            mock.patch.object(runner, "should_skip_idle_orchestrator", return_value=(False, "")),
            mock.patch.object(runner, "ask_orchestrator", ask),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            self.assertEqual(
                runner.run_project_cycle(proj, cfg_fallback, state, False, True, True),
                "retry_later",
            )
            self.assertEqual(state["projects"]["demo"]["last_status"], "orchestrator_failed")
            self.assertEqual(
                runner.run_project_cycle(proj, cfg_fallback, state, False, True, True),
                "retry_later",
            )
            self.assertEqual(state["projects"]["demo"]["last_status"], "orchestrator_bad_json")
            self.assertEqual(
                runner.run_project_cycle(proj, cfg_fallback, state, False, True, True),
                "idle",
            )
            self.assertEqual(state["projects"]["demo"]["last_status"], "idle_none")
            self.assertIn("idle_head", state["projects"]["demo"])
            self.assertEqual(
                runner.run_project_cycle(proj, cfg_fallback, state, False, True, True),
                "done",
            )
        self.assertEqual(ask.call_count, 4)
        self.assertEqual(state["projects"]["demo"]["last_status"], "approved_no_push:from-orchestrator")
        self.assertNotIn("idle_head", state["projects"]["demo"])

    def test_fifo_no_push_approved_after_failed_test_round(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "task-one",
                    "title": "Task One",
                    "instructions": "Implement it",
                    "acceptance_criteria": ["tests pass"],
                    "files_to_check": ["runner.py"],
                }
            ]
        )
        cfg = self._cfg(max_review_rounds=2)
        state = self._state()
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, "", "model"),
                (True, '{"verdict":"APPROVED"}', "model"),
            ]
        )
        with (
            self._run_cmd_patch(test_codes=[1, 0]),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), cfg, state, False, True, True
            )
        self.assertEqual(outcome, "done")
        self.assertEqual(invoke.call_count, 3)
        second_coder_prompt = invoke.call_args_list[1].args[2]
        self.assertIn("PREVIOUS REVIEW / TEST ISSUES TO FIX", second_coder_prompt)
        self.assertIn("test rc=1", second_coder_prompt)
        self.assertEqual(
            state["projects"]["demo"]["last_status"], "approved_no_push:task-one"
        )
        self.assertIsNone(state["projects"]["demo"]["active_task"])
        self.assertEqual(state["projects"]["demo"]["completed"][0]["pushed"], False)
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "done")

    def test_fifo_push_retries_commit_hook_then_succeeds_with_branch_switch(self) -> None:
        self._write_queue(
            [{"task_id": "feature-task", "title": "Feature Task", "branch": "feature"}]
        )
        cfg = self._cfg(max_review_rounds=2)
        state = self._state()
        long_msg = (
            "feat(ci): add workflow with syntax checks, secret scanning, and a "
            "strict coverage gate for every pull request"
        )
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": long_msg}), "model"),
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": long_msg}), "model"),
            ]
        )
        with (
            self._run_cmd_patch(
                guard_results=[
                    (1, "commit-msg: header-max-length exceeded"),
                    (0, "pushed"),
                ]
            ),
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(
                runner, "ensure_task_branch", return_value=(True, True, "")
            ) as ensure_branch,
            mock.patch.object(runner, "restore_default_branch") as restore_default,
        ):
            outcome = runner.run_project_cycle(
                self._proj(), cfg, state, False, False, True
            )
        self.assertEqual(outcome, "done")
        ensure_branch.assert_called_once_with(self.repo, "feature", "staging")
        restore_default.assert_called_once_with(self.repo, "staging", "demo")
        self.assertEqual(invoke.call_count, 4)
        completed = state["projects"]["demo"]["completed"][0]
        self.assertEqual(completed["pushed"], True)
        self.assertLessEqual(len(completed["commit_msg"].splitlines()[0]), 72)
        self.assertEqual(state["projects"]["demo"]["last_status"], "pushed:feature-task")
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "done")

    def test_blocked_invalid_branch_and_branch_switch_failure(self) -> None:
        state = self._state()
        self._write_queue([{"task_id": "protected", "title": "Protected", "branch": "main"}])
        with mock.patch.object(runner, "invoke_opencode") as invoke:
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome, "blocked")
        invoke.assert_not_called()
        self.assertIn("protected", state["projects"]["demo"]["blocked"][0]["task_id"])
        self.assertTrue(state["projects"]["demo"]["blocked"][0]["issues"])

        self._write_queue(
            [{"task_id": "switch-fail", "title": "Switch fail", "branch": "feature"}]
        )
        state2 = self._state()
        with (
            mock.patch.object(
                runner, "ensure_task_branch", return_value=(False, False, "checkout boom")
            ),
            mock.patch.object(runner, "invoke_opencode") as invoke,
        ):
            outcome2 = runner.run_project_cycle(
                self._proj(), self._cfg(), state2, False, True, True
            )
        self.assertEqual(outcome2, "blocked")
        invoke.assert_not_called()
        self.assertIn("checkout boom", state2["projects"]["demo"]["blocked"][0]["issues"][0])

    def test_startup_recovery_restores_task_branch_then_cycle_runs_without_wrong_branch_skip(self) -> None:
        self._git("checkout", "-b", "feature/crash")
        self._write_queue([{"task_id": "after-recovery", "title": "After recovery"}])
        state = {
            "projects": {
                "demo": {
                    "completed": [],
                    "blocked": [],
                    "active_task": None,
                    "last_status": "idle",
                    "branch_switch": {
                        "branch": "feature/crash",
                        "base_branch": "staging",
                        "task_id": "crashed-task",
                        "recorded_at": "2026-01-01T00:00:00Z",
                    },
                }
            },
            "daily_usage": {},
            "idle_notified": False,
        }
        runner.recover_interrupted_state(
            [self._proj()], self._cfg(), state, allow_dirty=False
        )
        self.assertEqual(runner.git_branch(self.repo), "staging")
        self.assertNotIn("branch_switch", state["projects"]["demo"])

        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: after recovery"}), "model"),
            ]
        )
        with mock.patch.object(runner, "invoke_opencode", invoke):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome, "done")
        self.assertEqual(
            state["projects"]["demo"]["last_status"], "approved_no_push:after-recovery"
        )
        self.assertNotIn("wrong_branch", str(state["projects"]["demo"]["last_status"]))

    def test_coder_and_reviewer_failures_reset_queue_to_pending(self) -> None:
        self._write_queue([{"task_id": "coder-fail", "title": "Coder fail"}])
        state = self._state()
        with mock.patch.object(
            runner, "invoke_opencode", return_value=(False, "", "model")
        ):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome, "retry_later")
        self.assertEqual(state["projects"]["demo"]["last_status"], "coder_failed:coder-fail")
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "pending")
        self.assertEqual(queued[0]["last_error"], "coder_failed")

        self._write_queue([{"task_id": "reviewer-fail", "title": "Reviewer fail"}])
        state2 = self._state()
        invoke = mock.Mock(side_effect=[(True, "", "model"), (False, "", "model")])
        with mock.patch.object(runner, "invoke_opencode", invoke):
            outcome2 = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state2, False, True, True
            )
        self.assertEqual(outcome2, "retry_later")
        self.assertEqual(
            state2["projects"]["demo"]["last_status"], "reviewer_failed:reviewer-fail"
        )
        queued2 = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued2[0]["status"], "pending")
        self.assertEqual(queued2[0]["last_error"], "reviewer_failed")

    def _assert_unhandled_cycle_cleanup(
        self, state: dict[str, object], task_id: str, error_substr: str
    ) -> None:
        pstate = state["projects"]["demo"]
        self.assertIsNone(pstate.get("active_task"))
        self.assertNotIn("branch_switch", pstate)
        self.assertIn("unhandled_error", str(pstate.get("last_status")))
        self.assertIn(error_substr, str(pstate.get("last_error")))
        self.assertEqual(runner.git_branch(self.repo), "staging")
        self.assertFalse(runner.git_is_dirty(self.repo))
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "pending")
        self.assertIn(error_substr, queued[0]["last_error"])
        self.assertNotEqual(runner.git_branch(self.repo), "feature/err-task")
        history_lines = runner.HISTORY_PATH.read_text(encoding="utf-8").splitlines()
        self.assertTrue(history_lines)
        entry = json.loads(history_lines[-1])
        self.assertEqual(entry["project"], "demo")
        self.assertEqual(entry["task_id"], task_id)
        self.assertEqual(entry["outcome"], "retry_later")
        self.assertIn(error_substr, entry["error"])
        saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
        saved_pstate = saved["projects"]["demo"]
        self.assertIsNone(saved_pstate.get("active_task"))
        self.assertIn("unhandled_error", str(saved_pstate.get("last_status")))
        self.assertIn(error_substr, str(saved_pstate.get("last_error")))

    def test_unhandled_coder_exception_cleans_queue_repo_branch_and_state(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "err-coder",
                    "title": "Coder crash",
                    "branch": "feature/err-task",
                }
            ]
        )
        state = self._state()

        def fake_invoke(repo, agent, prompt, cfg, state, label, **kwargs):
            (pathlib.Path(repo) / "wip.txt").write_text("wip\n", encoding="utf-8")
            raise RuntimeError("coder exploded")

        with mock.patch.object(runner, "invoke_opencode", side_effect=fake_invoke):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, False, False
            )
        self.assertEqual(outcome, "error")
        self._assert_unhandled_cycle_cleanup(state, "err-coder", "coder exploded")
        self.assertEqual(runner.git_is_dirty(self.repo), False)

    def test_unhandled_test_gate_exception_cleans_up(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "err-gate",
                    "title": "Gate crash",
                    "branch": "feature/err-task",
                }
            ]
        )
        state = self._state()

        def fake_invoke(repo, agent, prompt, cfg, state, label, **kwargs):
            (pathlib.Path(repo) / "wip.txt").write_text("wip\n", encoding="utf-8")
            return True, "", "model"

        orig_run_cmd = runner.run_cmd

        def fake_run_cmd(cmd, cwd, timeout, shell=False, **kwargs):
            if isinstance(cmd, str):
                raise RuntimeError("gate exploded")
            return orig_run_cmd(cmd, cwd, timeout, shell=shell, **kwargs)

        with (
            mock.patch.object(runner, "invoke_opencode", side_effect=fake_invoke),
            mock.patch.object(runner, "run_cmd", side_effect=fake_run_cmd),
        ):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd="true"), self._cfg(), state, False, False, False
            )
        self.assertEqual(outcome, "error")
        self._assert_unhandled_cycle_cleanup(state, "err-gate", "gate exploded")

    def test_unhandled_reviewer_exception_cleans_up(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "err-reviewer",
                    "title": "Reviewer crash",
                    "branch": "feature/err-task",
                }
            ]
        )
        state = self._state()

        def fake_invoke(repo, agent, prompt, cfg, state, label, **kwargs):
            if agent == "ao-coder":
                (pathlib.Path(repo) / "wip.txt").write_text("wip\n", encoding="utf-8")
                return True, "", "model"
            raise RuntimeError("reviewer exploded")

        with mock.patch.object(runner, "invoke_opencode", side_effect=fake_invoke):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, False, False
            )
        self.assertEqual(outcome, "error")
        self._assert_unhandled_cycle_cleanup(state, "err-reviewer", "reviewer exploded")

    def test_unhandled_git_guard_exception_cleans_up(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "err-guard",
                    "title": "Guard crash",
                    "branch": "feature/err-task",
                }
            ]
        )
        state = self._state()
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: guard"})

        def fake_invoke(repo, agent, prompt, cfg, state, label, **kwargs):
            if agent == "ao-coder":
                (pathlib.Path(repo) / "wip.txt").write_text("wip\n", encoding="utf-8")
                return True, "", "model"
            return True, approved, "model"

        orig_run_cmd = runner.run_cmd

        def fake_run_cmd(cmd, cwd, timeout, shell=False, **kwargs):
            if cmd and str(cmd[0]) == str(runner.GIT_GUARD):
                raise RuntimeError("guard exploded")
            return orig_run_cmd(cmd, cwd, timeout, shell=shell, **kwargs)

        with (
            mock.patch.object(runner, "invoke_opencode", side_effect=fake_invoke),
            mock.patch.object(runner, "run_cmd", side_effect=fake_run_cmd),
        ):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, False, False
            )
        self.assertEqual(outcome, "error")
        self._assert_unhandled_cycle_cleanup(state, "err-guard", "guard exploded")

    def test_unhandled_step_log_write_exception_cleans_up(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "err-step-log",
                    "title": "Step log crash",
                    "branch": "feature/err-task",
                }
            ]
        )
        state = self._state()
        orig_run_cmd = runner.run_cmd
        orig_write_text = pathlib.Path.write_text

        def fake_run_cmd(cmd, cwd, timeout, shell=False, **kwargs):
            if cmd and str(cmd[0]) == str(runner.OPENCODE_BIN):
                (pathlib.Path(cwd) / "wip.txt").write_text("wip\n", encoding="utf-8")
                return subprocess.CompletedProcess(cmd, 0, "done\n", "")
            return orig_run_cmd(cmd, cwd, timeout, shell=shell, **kwargs)

        def fake_write_text(self_path, data, *args, **kwargs):
            if self_path.name == "demo-repo-coder-err-step-log-r1.log":
                raise RuntimeError("step log exploded")
            return orig_write_text(self_path, data, *args, **kwargs)

        cfg = self._cfg(
            primary_model="tokenrouter-local/demo-free",
            max_opencode_free_calls_per_day=30,
        )
        with (
            mock.patch.object(runner, "run_cmd", side_effect=fake_run_cmd),
            mock.patch.object(pathlib.Path, "write_text", fake_write_text),
        ):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), cfg, state, False, False, False
            )
        self.assertEqual(outcome, "error")
        self._assert_unhandled_cycle_cleanup(state, "err-step-log", "step log exploded")

    def test_architecture_tier_threaded_to_invocations_and_pauses_on_failure(self) -> None:
        self._write_queue(
            [{"task_id": "arch-task", "title": "Refactor core", "tier": "architecture"}]
        )
        state = self._state()
        invoke = mock.Mock(return_value=(False, "HTTP 429 rate limit exceeded", "m-arch"))
        with mock.patch.object(runner, "invoke_opencode", invoke):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome, "retry_later")
        self.assertEqual(invoke.call_args.kwargs.get("tier"), "architecture")
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "pending")  # paused, not blocked/rewritten

    def test_reviewer_invalid_json_and_changes_requested_block_after_rounds(self) -> None:
        self._write_queue([{"task_id": "invalid-json", "title": "Invalid JSON"}])
        state = self._state()
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, "not json", "model")])
        with mock.patch.object(runner, "invoke_opencode", invoke):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome, "blocked")
        self.assertEqual(state["projects"]["demo"]["last_status"], "blocked:invalid-json")
        self.assertIn(
            "Reviewer did not return valid JSON",
            state["projects"]["demo"]["blocked"][0]["issues"][0],
        )

        self._write_queue([{"task_id": "changes", "title": "Changes requested"}])
        state2 = self._state()
        verdict = json.dumps(
            {
                "verdict": "CHANGES_REQUESTED",
                "summary": "needs work",
                "issues": ["missing test", "typo"],
            }
        )
        invoke2 = mock.Mock(side_effect=[(True, "", "model"), (True, verdict, "model")])
        with mock.patch.object(runner, "invoke_opencode", invoke2):
            outcome2 = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state2, False, True, True
            )
        self.assertEqual(outcome2, "blocked")
        self.assertEqual(state2["projects"]["demo"]["blocked"][0]["issues"], ["missing test", "typo"])

    def test_git_guard_failure_blocks_and_marks_queue(self) -> None:
        self._write_queue([{"task_id": "guard-fail", "title": "Guard fail"}])
        state = self._state()
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: x"}), "model"),
            ]
        )
        with (
            self._run_cmd_patch(guard_results=[(1, "secret detected in diff")]),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(), state, False, False, True
            )
        self.assertEqual(outcome, "blocked")
        self.assertEqual(state["projects"]["demo"]["last_status"], "git_push_failed:guard-fail")
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["last_error"], "git_push_failed")

    def test_git_push_failed_records_consistent_blocked_state_and_queue_metadata(self) -> None:
        self._write_queue([{"task_id": "push-fail", "title": "Push Fail"}])
        state = self._state()
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: push fail"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        with (
            self._run_cmd_patch(guard_results=[(1, "REFUSING PUSH: no 'origin' remote configured")]),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(max_review_rounds=2), state, False, False, True
            )
        self.assertEqual(outcome, "blocked")
        pstate = state["projects"]["demo"]
        self.assertEqual(pstate["last_status"], "git_push_failed:push-fail")
        self.assertIsNone(pstate["active_task"])
        blocked = pstate["blocked"]
        self.assertEqual(len(blocked), 1)
        entry = blocked[0]
        self.assertEqual(entry["task_id"], "push-fail")
        self.assertEqual(entry["last_error"], "git_push_failed")
        self.assertEqual(entry["guard_failure"], "hard_refusal")
        self.assertIn("no 'origin' remote configured", entry["issues"][0])
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["last_error"], entry["last_error"])
        self.assertEqual(queued[0]["issues"], entry["issues"])
        self.assertEqual(queued[0]["guard_failure"], entry["guard_failure"])

    def test_requeue_during_active_cycle_is_not_overwritten_by_save(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "old-blocked",
                    "title": "Old Blocked",
                    "status": "blocked",
                    "last_error": "old failure",
                    "issues": ["old failure"],
                },
                {"task_id": "next-task", "title": "Next Task", "status": "pending"},
            ]
        )
        runner.save_json_atomic(
            runner.STATE_PATH,
            {
                "projects": {
                    "demo": {
                        "last_status": "blocked:old-blocked",
                        "completed": [],
                        "blocked": [
                            {
                                "task_id": "old-blocked",
                                "title": "Old Blocked",
                                "last_error": "old failure",
                                "issues": ["old failure"],
                            }
                        ],
                    }
                },
                "daily_usage": {},
                "idle_notified": False,
            },
        )
        state = runner.load_json(runner.STATE_PATH, self._state())
        runner.seed_state_progress_baseline(state)
        proj = self._proj(test_cmd="")
        cfg = self._cfg(max_review_rounds=1)
        requeued_during_cycle: list[int] = []
        calls: list[str] = []

        def fake_invoke(
            repo: pathlib.Path,
            agent: str,
            prompt: str,
            cfg_arg: dict[str, object],
            state_arg: dict[str, object],
            step: str,
            **kwargs: object,
        ) -> tuple[bool, str, str]:
            calls.append(agent)
            if agent == "ao-coder":
                # Simulate an external `--requeue old-blocked` while the cycle is active.
                requeued_during_cycle.append(
                    runner.requeue_task(proj, cfg, "old-blocked")
                )
                return True, "", "model"
            return (
                True,
                json.dumps(
                    {
                        "verdict": "CHANGES_REQUESTED",
                        "summary": "still broken",
                        "issues": ["still broken"],
                    }
                ),
                "model",
            )

        with mock.patch.object(runner, "invoke_opencode", side_effect=fake_invoke):
            outcome = runner.run_project_cycle(proj, cfg, state, False, True, True)
        self.assertEqual(outcome, "blocked")
        self.assertEqual(requeued_during_cycle, [0])
        self.assertEqual(calls, ["ao-coder", "ao-reviewer"])
        saved = json.loads(runner.STATE_PATH.read_text(encoding="utf-8"))
        blocked_ids = [b.get("task_id") for b in saved["projects"]["demo"]["blocked"]]
        self.assertNotIn("old-blocked", blocked_ids)
        self.assertIn("next-task", blocked_ids)
        new_entry = next(
            b for b in saved["projects"]["demo"]["blocked"] if b.get("task_id") == "next-task"
        )
        self.assertEqual(new_entry["last_error"], "still broken")
        self.assertEqual(new_entry["issues"], ["still broken"])
        queued = {t["task_id"]: t for t in json.loads(self.queue_path.read_text(encoding="utf-8"))}
        self.assertEqual(queued["old-blocked"]["status"], "pending")
        self.assertEqual(queued["next-task"]["status"], "blocked")

    def test_git_guard_no_changes_blocks_without_done_or_push(self) -> None:
        self._write_queue([{"task_id": "no-op", "title": "No op"}])
        state = self._state()
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: x"}), "model"),
            ]
        )
        with (
            self._run_cmd_patch(
                guard_results=[(runner.GIT_GUARD_NO_CHANGES_EXIT, "[git-guard] No staged changes to commit (no_changes_to_commit).")]
            ),
            mock.patch.object(runner, "invoke_opencode", invoke),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(), state, False, False, False
            )
        self.assertEqual(outcome, "blocked")
        pstate = state["projects"]["demo"]
        self.assertEqual(pstate["last_status"], "blocked:no-op")
        self.assertEqual(pstate["completed"], [])
        self.assertIsNone(pstate["active_task"])
        blocked = pstate["blocked"][0]
        self.assertEqual(blocked["task_id"], "no-op")
        self.assertEqual(blocked["last_error"], "no_changes_to_commit")
        self.assertEqual(blocked["issues"], ["no_changes_to_commit"])
        self.assertIs(blocked["pushed"], False)
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["last_error"], "no_changes_to_commit")
        self.assertEqual(queued[0]["issues"], ["no_changes_to_commit"])
        self.assertIs(queued[0]["pushed"], False)
        history = [
            json.loads(line)
            for line in runner.HISTORY_PATH.read_text(encoding="utf-8").splitlines()
        ]
        self.assertEqual(history[-1]["outcome"], "blocked")
        self.assertEqual(history[-1]["error"], "no_changes_to_commit")
        self.assertIs(history[-1]["pushed"], False)
        self.assertFalse(runner.git_is_dirty(self.repo))
        self.assertEqual(runner.git_branch(self.repo), "staging")

    def test_push_failure_after_commit_preserves_pending_then_retries_without_coder_and_runs_pr_ci(self) -> None:
        self._write_queue(
            [{"task_id": "push-retry", "title": "Push Retry", "branch": "feature"}]
        )
        state = self._state()
        cfg = self._cfg(
            max_review_rounds=1,
            open_pr=True,
            wait_for_ci=True,
            push_retry_backoff_sec=0,
        )
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: push retry"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        patch, record = self._guard_sequence_patch(
            initial_rc=runner.GIT_GUARD_PUSH_PENDING_EXIT,
            retry_rc=0,
            retry_error="",
        )
        with (
            patch,
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(
                runner, "ensure_pull_request", return_value=(True, "https://github.com/o/r/pull/42")
            ),
            mock.patch.object(runner, "poll_pr_checks", return_value=("passed", "")),
        ):
            outcome = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)

        self.assertEqual(outcome, "retry_later")
        self.assertEqual(invoke.call_count, 2)
        self.assertEqual(runner.git_branch(self.repo), "staging")
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "pending")
        marker = queued[0]["push_pending"]
        self.assertEqual(marker["task_id"], "push-retry")
        self.assertEqual(marker["branch"], "feature")
        self.assertEqual(marker["commit"], record["initial_commit"])
        self.assertIn("unable to access origin", marker["last_error"])
        self.assertEqual(marker["attempts"], 1)
        self.assertEqual(queued[0]["last_error"], marker["last_error"])
        pstate = state["projects"]["demo"]
        self.assertIsNone(pstate["active_task"])
        self.assertEqual(pstate["last_status"], "push_pending:push-retry")
        self.assertEqual(pstate["blocked"], [])
        self.assertEqual(pstate["completed"], [])

        invoke_retry = mock.Mock()
        with (
            patch,
            mock.patch.object(runner, "invoke_opencode", invoke_retry),
            mock.patch.object(
                runner, "ensure_pull_request", return_value=(True, "https://github.com/o/r/pull/42")
            ) as ensure_pr,
            mock.patch.object(runner, "poll_pr_checks", return_value=("passed", "")) as poll,
        ):
            outcome2 = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)

        self.assertEqual(outcome2, "done")
        invoke_retry.assert_not_called()
        ensure_pr.assert_called_once()
        poll.assert_called_once()
        guard_calls = record["guard_calls"]
        self.assertEqual(len(guard_calls), 2)
        self.assertEqual(
            guard_calls[1],
            [str(runner.GIT_GUARD), "--push-only", str(self.repo), "feature"],
        )
        completed = state["projects"]["demo"]["completed"][-1]
        self.assertEqual(completed["task_id"], "push-retry")
        self.assertIs(completed["pushed"], True)
        self.assertEqual(completed["pr_url"], "https://github.com/o/r/pull/42")
        self.assertEqual(completed["ci_status"], "passed")
        self.assertEqual(state["projects"]["demo"]["last_status"], "pushed:push-retry")
        self.assertEqual(runner.git_branch(self.repo), "staging")
        queued2 = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued2[0]["status"], "done")
        self.assertNotIn("push_pending", queued2[0])
        self.assertNotIn("last_error", queued2[0])

    def test_push_pending_retry_conflict_blocks_with_actionable_details(self) -> None:
        self._write_queue(
            [{"task_id": "push-conflict", "title": "Push Conflict", "branch": "feature"}]
        )
        state = self._state()
        cfg = self._cfg(max_review_rounds=1, push_retry_backoff_sec=0)
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: push"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        patch, record = self._guard_sequence_patch(
            initial_rc=runner.GIT_GUARD_PUSH_PENDING_EXIT,
            retry_rc=runner.GIT_GUARD_REBASE_CONFLICT_EXIT,
            retry_error="CONFLICT (content): Merge conflict in feature.txt",
        )
        with patch, mock.patch.object(runner, "invoke_opencode", invoke):
            outcome1 = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)
        self.assertEqual(outcome1, "retry_later")
        self.assertEqual(invoke.call_count, 2)

        invoke2 = mock.Mock()
        with patch, mock.patch.object(runner, "invoke_opencode", invoke2):
            outcome2 = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)
        self.assertEqual(outcome2, "blocked")
        invoke2.assert_not_called()
        self.assertEqual(len(record["guard_calls"]), 2)
        pstate = state["projects"]["demo"]
        self.assertIsNone(pstate["active_task"])
        self.assertEqual(pstate["last_status"], "git_push_failed:push-conflict")
        blocked = pstate["blocked"][0]
        self.assertEqual(blocked["task_id"], "push-conflict")
        self.assertEqual(blocked["guard_failure"], "rebase_conflict")
        self.assertEqual(blocked["last_error"], "git_push_failed")
        self.assertEqual(blocked["commit"], record["initial_commit"])
        self.assertEqual(blocked["branch"], "feature")
        self.assertIn("Rebase conflict", blocked["issues"][0])
        self.assertIn("CONFLICT (content)", blocked["issues"][0])
        self.assertIn("Resolve manually", blocked["issues"][0])
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["guard_failure"], "rebase_conflict")
        self.assertNotIn("push_pending", queued[0])
        self.assertEqual(runner.git_branch(self.repo), "staging")

    def test_push_pending_retry_exhausted_blocks_with_actionable_details(self) -> None:
        self._write_queue([{"task_id": "push-exhaust", "title": "Push Exhaust"}])
        state = self._state()
        cfg = self._cfg(
            max_review_rounds=1,
            push_retry_max_attempts=2,
            push_retry_backoff_sec=0,
        )
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: push"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        patch, record = self._guard_sequence_patch(
            initial_rc=runner.GIT_GUARD_PUSH_PENDING_EXIT,
            retry_rc=runner.GIT_GUARD_PUSH_PENDING_EXIT,
            retry_error="fatal: remote rejected the push",
            commit_message="feat: push",
        )
        with patch, mock.patch.object(runner, "invoke_opencode", invoke):
            outcome1 = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)
        self.assertEqual(outcome1, "retry_later")
        queued1 = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued1[0]["push_pending"]["attempts"], 1)

        invoke2 = mock.Mock()
        with patch, mock.patch.object(runner, "invoke_opencode", invoke2):
            outcome2 = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)
        self.assertEqual(outcome2, "blocked")
        invoke2.assert_not_called()
        self.assertEqual(len(record["guard_calls"]), 2)
        blocked = state["projects"]["demo"]["blocked"][0]
        self.assertEqual(blocked["task_id"], "push-exhaust")
        self.assertEqual(blocked["guard_failure"], "push_retry_exhausted")
        self.assertEqual(blocked["attempts"], 2)
        self.assertEqual(blocked["max_attempts"], 2)
        self.assertEqual(blocked["commit"], record["initial_commit"])
        self.assertEqual(blocked["branch"], "staging")
        self.assertIn("Push retry failed 2/2 times", blocked["issues"][0])
        self.assertIn("remote rejected the push", blocked["issues"][0])
        self.assertIn("push manually", blocked["issues"][0])
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["guard_failure"], "push_retry_exhausted")
        self.assertNotIn("push_pending", queued[0])

    def test_initial_push_conflict_blocks_with_actionable_details(self) -> None:
        self._write_queue([{"task_id": "initial-conflict", "title": "Initial Conflict"}])
        state = self._state()
        cfg = self._cfg(max_review_rounds=3)
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: conflict"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        patch, record = self._guard_sequence_patch(
            initial_rc=runner.GIT_GUARD_REBASE_CONFLICT_EXIT,
            retry_rc=0,
            retry_error="",
            commit_message="feat: conflict",
        )
        with patch, mock.patch.object(runner, "invoke_opencode", invoke):
            outcome = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)
        self.assertEqual(outcome, "blocked")
        self.assertEqual(invoke.call_count, 2)
        blocked = state["projects"]["demo"]["blocked"][0]
        self.assertEqual(blocked["guard_failure"], "rebase_conflict")
        self.assertEqual(blocked["commit"], record["initial_commit"])
        self.assertIn("Rebase conflict", blocked["issues"][0])
        self.assertIn("Resolve manually", blocked["issues"][0])
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["guard_failure"], "rebase_conflict")

    def test_push_pending_respects_backoff_before_retrying(self) -> None:
        self._write_queue([{"task_id": "push-wait", "title": "Push Wait"}])
        state = self._state()
        cfg = self._cfg(max_review_rounds=1, push_retry_backoff_sec=120)
        approved = json.dumps({"verdict": "APPROVED", "commit_message": "feat: wait"})
        invoke = mock.Mock(side_effect=[(True, "", "model"), (True, approved, "model")])
        patch, record = self._guard_sequence_patch(
            initial_rc=runner.GIT_GUARD_PUSH_PENDING_EXIT,
            retry_rc=0,
            retry_error="",
            commit_message="feat: wait",
        )
        with patch, mock.patch.object(runner, "invoke_opencode", invoke):
            outcome1 = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)
        self.assertEqual(outcome1, "retry_later")
        self.assertEqual(len(record["guard_calls"]), 1)
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "pending")
        self.assertIn("next_retry_at", queued[0]["push_pending"])

        invoke2 = mock.Mock()
        with patch, mock.patch.object(runner, "invoke_opencode", invoke2):
            outcome2 = runner.run_project_cycle(self._proj(), cfg, state, False, False, False)
        self.assertEqual(outcome2, "retry_later")
        invoke2.assert_not_called()
        self.assertEqual(len(record["guard_calls"]), 1)
        queued2 = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued2[0]["status"], "pending")
        self.assertEqual(queued2[0]["push_pending"]["commit"], record["initial_commit"])

    def test_cycle_records_history_for_done_blocked_retry_later(self) -> None:
        self._write_queue([{"task_id": "history-done", "title": "History Done"}])
        state = self._state()
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model-a"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: history"}), "model-b"),
            ]
        )
        with mock.patch.object(runner, "invoke_opencode", invoke):
            outcome = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome, "done")

        self._write_queue([{"task_id": "history-blocked", "title": "History Blocked", "branch": "main"}])
        with mock.patch.object(runner, "invoke_opencode") as invoke_blocked:
            outcome2 = runner.run_project_cycle(
                self._proj(), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome2, "blocked")
        invoke_blocked.assert_not_called()

        self._write_queue([{"task_id": "history-retry", "title": "History Retry"}])
        with mock.patch.object(runner, "invoke_opencode", return_value=(False, "", "model-c")):
            outcome3 = runner.run_project_cycle(
                self._proj(test_cmd=""), self._cfg(), state, False, True, True
            )
        self.assertEqual(outcome3, "retry_later")

        lines = runner.HISTORY_PATH.read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(lines), 3)
        entries = [json.loads(line) for line in lines]
        self.assertEqual([e["outcome"] for e in entries], ["done", "blocked", "retry_later"])
        done_entry = entries[0]
        self.assertEqual(done_entry["project"], "demo")
        self.assertEqual(done_entry["task_id"], "history-done")
        self.assertEqual(done_entry["source"], "queue")
        self.assertEqual(done_entry["branch"], "staging")
        self.assertEqual(done_entry["rounds"], 1)
        self.assertEqual(done_entry["models_used"], ["model-a", "model-b"])
        self.assertEqual(done_entry["commit_msg"], "feat: history")
        self.assertFalse(done_entry["pushed"])
        self.assertEqual(done_entry["error"], "")
        self.assertIn("timestamp", done_entry)
        self.assertGreaterEqual(done_entry["duration_sec"], 0)
        self.assertEqual(entries[1]["error"], "refusing protected branch 'main' as a per-task target")
        self.assertEqual(entries[2]["error"], "coder_failed")
        self.assertEqual(entries[2]["models_used"], ["model-c"])

    def test_scope_guardrail_violation_blocks_round_before_reviewer(self) -> None:
        self._write_queue(
            [
                {
                    "task_id": "scope-task",
                    "title": "Scope task",
                    "max_files_changed": 1,
                }
            ]
        )
        state = self._state()
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED"}), "model"),
            ]
        )
        violation = ["Diff scope guardrail: 2 changed file(s) exceeds max_files_changed=1"]
        with (
            self._run_cmd_patch(test_codes=[0, 0]),
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(
                runner, "check_diff_scope_guardrails", side_effect=[[violation[0]], []]
            ),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(max_review_rounds=3), state, False, True, True
            )
        self.assertEqual(outcome, "done")
        self.assertEqual(invoke.call_count, 3)
        agents = [c.args[1] for c in invoke.call_args_list]
        self.assertEqual(agents, ["ao-coder", "ao-coder", "ao-reviewer"])
        second_coder_prompt = invoke.call_args_list[1].args[2]
        self.assertIn(violation[0], second_coder_prompt)

    def test_scope_guardrail_failure_exhausts_rounds(self) -> None:
        self._write_queue([{"task_id": "scope-block", "title": "Scope block"}])
        state = self._state()
        invoke = mock.Mock(side_effect=[(True, "", "model")])
        with (
            self._run_cmd_patch(test_codes=[0]),
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(
                runner, "check_diff_scope_guardrails", return_value=["scope violation"]
            ),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(max_review_rounds=1), state, False, True, True
            )
        self.assertEqual(outcome, "blocked")
        self.assertEqual(invoke.call_count, 1)
        self.assertIn("scope violation", state["projects"]["demo"]["blocked"][0]["issues"])


    def test_open_pr_disabled_by_default_does_not_call_gh(self) -> None:
        self._write_queue(
            [{"task_id": "no-pr", "title": "No PR", "branch": "feature"}]
        )
        state = self._state()
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: x"}), "model"),
            ]
        )
        with (
            self._run_cmd_patch(guard_results=[(0, "pushed")]),
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(runner, "ensure_task_branch", return_value=(True, True, "")),
            mock.patch.object(runner, "restore_default_branch"),
            mock.patch.object(runner, "ensure_pull_request") as ensure_pr,
            mock.patch.object(runner, "poll_pr_checks") as poll,
        ):
            outcome = runner.run_project_cycle(
                self._proj(), self._cfg(), state, False, False, True
            )
        self.assertEqual(outcome, "done")
        ensure_pr.assert_not_called()
        poll.assert_not_called()
        completed = state["projects"]["demo"]["completed"][0]
        self.assertNotIn("pr_url", completed)
        self.assertNotIn("ci_status", completed)

    def test_open_pr_creates_pr_and_records_url(self) -> None:
        self._write_queue(
            [{"task_id": "pr-task", "title": "PR Task", "branch": "feature"}]
        )
        state = self._state()
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: x"}), "model"),
            ]
        )
        with (
            self._run_cmd_patch(guard_results=[(0, "pushed")]),
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(runner, "ensure_task_branch", return_value=(True, True, "")),
            mock.patch.object(runner, "restore_default_branch"),
            mock.patch.object(
                runner, "ensure_pull_request", return_value=(True, "https://github.com/o/r/pull/5")
            ) as ensure_pr,
            mock.patch.object(runner, "poll_pr_checks") as poll,
        ):
            outcome = runner.run_project_cycle(
                self._proj(open_pr=True), self._cfg(), state, False, False, True
            )
        self.assertEqual(outcome, "done")
        ensure_pr.assert_called_once()
        self.assertEqual(ensure_pr.call_args.args[1:3], ("feature", "staging"))
        poll.assert_not_called()
        completed = state["projects"]["demo"]["completed"][0]
        self.assertEqual(completed["pr_url"], "https://github.com/o/r/pull/5")
        self.assertNotIn("ci_status", completed)
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["pr_url"], "https://github.com/o/r/pull/5")

    def test_wait_for_ci_failure_feeds_back_into_next_round(self) -> None:
        self._write_queue(
            [{"task_id": "ci-task", "title": "CI Task", "branch": "feature"}]
        )
        state = self._state()
        cfg = self._cfg(max_review_rounds=2, open_pr=True, wait_for_ci=True)
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: x"}), "model"),
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "fix: ci"}), "model"),
            ]
        )
        poll = mock.Mock(side_effect=[("failed", "build failed"), ("passed", "")])
        with (
            self._run_cmd_patch(test_codes=[0, 0], guard_results=[(0, "pushed"), (0, "pushed")]),
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(runner, "ensure_task_branch", return_value=(True, True, "")),
            mock.patch.object(runner, "restore_default_branch"),
            mock.patch.object(
                runner, "ensure_pull_request", return_value=(True, "https://github.com/o/r/pull/8")
            ),
            mock.patch.object(runner, "poll_pr_checks", poll),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), cfg, state, False, False, True
            )
        self.assertEqual(outcome, "done")
        self.assertEqual(invoke.call_count, 4)
        second_coder_prompt = invoke.call_args_list[2].args[2]
        self.assertIn("CI checks failed", second_coder_prompt)
        self.assertIn("build failed", second_coder_prompt)
        self.assertEqual(poll.call_count, 2)
        completed = state["projects"]["demo"]["completed"][0]
        self.assertEqual(completed["pr_url"], "https://github.com/o/r/pull/8")
        self.assertEqual(completed["ci_status"], "passed")
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "done")
        self.assertEqual(queued[0]["pr_url"], "https://github.com/o/r/pull/8")
        self.assertEqual(queued[0]["ci_status"], "passed")

    def test_ci_failure_rounds_exhausted_blocks_with_pr_url(self) -> None:
        self._write_queue(
            [{"task_id": "ci-block", "title": "CI Block", "branch": "feature"}]
        )
        state = self._state()
        cfg = self._cfg(max_review_rounds=1, open_pr=True, wait_for_ci=True)
        invoke = mock.Mock(
            side_effect=[
                (True, "", "model"),
                (True, json.dumps({"verdict": "APPROVED", "commit_message": "feat: x"}), "model"),
            ]
        )
        with (
            self._run_cmd_patch(guard_results=[(0, "pushed")]),
            mock.patch.object(runner, "invoke_opencode", invoke),
            mock.patch.object(runner, "ensure_task_branch", return_value=(True, True, "")),
            mock.patch.object(runner, "restore_default_branch"),
            mock.patch.object(
                runner, "ensure_pull_request", return_value=(True, "https://github.com/o/r/pull/12")
            ),
            mock.patch.object(runner, "poll_pr_checks", return_value=("failed", "lint failed")),
        ):
            outcome = runner.run_project_cycle(
                self._proj(), cfg, state, False, False, True
            )
        self.assertEqual(outcome, "blocked")
        blocked = state["projects"]["demo"]["blocked"][0]
        self.assertEqual(blocked["pr_url"], "https://github.com/o/r/pull/12")
        self.assertEqual(blocked["ci_status"], "failed")
        self.assertIn("lint failed", blocked["issues"][0])
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "blocked")
        self.assertEqual(queued[0]["pr_url"], "https://github.com/o/r/pull/12")

class TestDiffScopeGuardrails(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo = self.tmp / "scope-repo"
        _init_repo(self.repo)

    def test_disabled_defaults_return_no_violations(self) -> None:
        (self.repo / "base.txt").write_text("v1\nv2\nv3\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("a\nb\nc\n", encoding="utf-8")
        self.assertEqual(runner.check_diff_scope_guardrails(self.repo, {}, {}, {}), [])
        self.assertEqual(
            runner.check_diff_scope_guardrails(
                self.repo,
                {"max_files_changed": 0, "max_lines_changed": 0, "allowed_paths": [], "forbidden_paths": []},
                {},
                {},
            ),
            [],
        )

    def test_max_files_changed(self) -> None:
        (self.repo / "base.txt").write_text("changed\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("new\n", encoding="utf-8")
        violations = runner.check_diff_scope_guardrails(
            self.repo, {"max_files_changed": 1}, {}, {}
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("max_files_changed=1", violations[0])
        self.assertIn("2 changed file(s)", violations[0])
        self.assertEqual(
            runner.check_diff_scope_guardrails(self.repo, {"max_files_changed": 2}, {}, {}), []
        )

    def test_max_lines_changed_counts_numstat_and_untracked(self) -> None:
        # 2 added lines in tracked file, 3 lines in untracked file => 5 total
        (self.repo / "base.txt").write_text("v1\nline2\nline3\n", encoding="utf-8")
        (self.repo / "untracked.txt").write_text("u1\nu2\nu3\n", encoding="utf-8")
        violations = runner.check_diff_scope_guardrails(
            self.repo, {"max_lines_changed": 4}, {}, {}
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("max_lines_changed=4", violations[0])
        self.assertIn("5 changed line(s)", violations[0])
        self.assertEqual(
            runner.check_diff_scope_guardrails(self.repo, {"max_lines_changed": 5}, {}, {}), []
        )

    def test_allowed_paths_prefix_and_glob(self) -> None:
        (self.repo / "src").mkdir()
        (self.repo / "src" / "a.py").write_text("print('a')\n", encoding="utf-8")
        (self.repo / "docs").mkdir()
        (self.repo / "docs" / "x.md").write_text("# doc\n", encoding="utf-8")
        violations = runner.check_diff_scope_guardrails(
            self.repo, {"allowed_paths": ["src/"]}, {}, {}
        )
        self.assertEqual(len(violations), 1)
        self.assertIn("docs/x.md", violations[0])
        self.assertIn("allowed_paths", violations[0])
        self.assertEqual(
            runner.check_diff_scope_guardrails(
                self.repo, {"allowed_paths": ["src/", "docs/"]}, {}, {}
            ),
            [],
        )
        glob_violations = runner.check_diff_scope_guardrails(
            self.repo, {"allowed_paths": ["*.md"]}, {}, {}
        )
        self.assertEqual(len(glob_violations), 1)
        self.assertIn("src/a.py", glob_violations[0])

    def test_forbidden_paths_prefix_and_glob(self) -> None:
        (self.repo / "secrets").mkdir()
        (self.repo / "secrets" / "key.txt").write_text("shh\n", encoding="utf-8")
        (self.repo / "notes.key").write_text("shh\n", encoding="utf-8")
        (self.repo / "src").mkdir()
        (self.repo / "src" / "ok.py").write_text("ok\n", encoding="utf-8")
        violations = runner.check_diff_scope_guardrails(
            self.repo, {"forbidden_paths": ["secrets/", "*.key"]}, {}, {}
        )
        joined = "\n".join(violations)
        self.assertIn("secrets/key.txt", joined)
        self.assertIn("notes.key", joined)
        self.assertNotIn("src/ok.py", joined)
        self.assertTrue(all("forbidden_paths" in v for v in violations))

    def test_task_overrides_project_overrides_global(self) -> None:
        (self.repo / "base.txt").write_text("a\nb\nc\n", encoding="utf-8")
        (self.repo / "extra.txt").write_text("x\n", encoding="utf-8")
        # global limit 1, project overrides to 5 -> ok
        self.assertEqual(
            runner.check_diff_scope_guardrails(
                self.repo, {}, {"max_files_changed": 5}, {"max_files_changed": 1}
            ),
            [],
        )
        # task overrides project to 1 -> violation
        violations = runner.check_diff_scope_guardrails(
            self.repo,
            {"max_files_changed": 1},
            {"max_files_changed": 5},
            {"max_files_changed": 1},
        )
        self.assertEqual(len(violations), 1)
        # task empty disables even with project set (unset/empty disables)
        self.assertEqual(
            runner.check_diff_scope_guardrails(
                self.repo, {"max_files_changed": 0}, {"max_files_changed": 1}, {}
            ),
            [],
        )


class TestDependencyGatingAndRequeue(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.queues = self.tmp / "queues"
        self.queues.mkdir()
        self.queue_path = self.queues / "demo.json"
        self.state_path = self.tmp / "state" / "state.json"
        self.orig = (runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH)
        runner.LOGS_DIR = self.tmp / "logs"
        runner.STATE_PATH = self.state_path
        runner.STATE_LOCK_PATH = self.state_path.with_name("state.lock")
        runner._LAST_LOGGED_SKIP.clear()

    def tearDown(self) -> None:
        runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = self.orig
        runner._LAST_LOGGED_SKIP.clear()

    def _proj(self) -> dict[str, object]:
        return {"name": "demo", "path": str(self.tmp / "repo"), "branch": "staging"}

    def _write_queue(self, items: list[dict[str, object]]) -> None:
        self.queue_path.write_text(json.dumps(items), encoding="utf-8")

    def test_normalize_task_preserves_depends_on_and_legacy_entries(self) -> None:
        proj = self._proj()
        nt = runner.normalize_task(
            {"task_id": "child", "title": "Child", "depends_on": ["First Task", "first-task", "Other/Task!"]},
            proj,
        )
        self.assertEqual(nt["depends_on"], ["first-task", "other-task"])
        legacy = runner.normalize_task({"task_id": "legacy", "title": "Legacy"}, proj)
        self.assertEqual(legacy["depends_on"], [])
        shorthand = runner.normalize_task("Plain string task", proj)
        self.assertEqual(shorthand["depends_on"], [])

    def test_pop_skips_unmet_dependencies_and_unlocks_when_done(self) -> None:
        proj = self._proj()
        items: list[dict[str, object]] = [
            {"task_id": "child", "title": "Child", "status": "pending", "depends_on": ["parent"]},
            {"task_id": "parent", "title": "Parent", "status": "pending"},
        ]
        self._write_queue(items)
        popped = runner.pop_next_queued_task(self.queue_path, proj, {"completed": [], "blocked": []})
        self.assertIsNotNone(popped)
        assert popped is not None
        idx, nt, _ = popped
        self.assertEqual((idx, nt["task_id"]), (1, "parent"))

        # Satisfied via state completed.
        popped = runner.pop_next_queued_task(
            self.queue_path, proj, {"completed": [{"task_id": "parent"}], "blocked": []}
        )
        assert popped is not None
        self.assertEqual(popped[1]["task_id"], "child")

        # Satisfied via a queue item marked done.
        self._write_queue(
            [
                {"task_id": "parent", "title": "Parent", "status": "done"},
                {"task_id": "child", "title": "Child", "status": "pending", "depends_on": ["parent"]},
            ]
        )
        popped = runner.pop_next_queued_task(self.queue_path, proj, {"completed": [], "blocked": []})
        assert popped is not None
        self.assertEqual(popped[1]["task_id"], "child")

    def test_pop_handles_blocked_missing_and_self_dependencies(self) -> None:
        proj = self._proj()
        self._write_queue(
            [
                {"task_id": "blocked-parent", "title": "Blocked", "status": "blocked"},
                {"task_id": "blocked-child", "title": "BC", "status": "pending", "depends_on": ["blocked-parent"]},
                {"task_id": "missing-child", "title": "MC", "status": "pending", "depends_on": ["does-not-exist"]},
                {"task_id": "self-child", "title": "SC", "status": "pending", "depends_on": ["self-child"]},
            ]
        )
        with mock.patch.object(runner, "log") as log_mock:
            popped = runner.pop_next_queued_task(self.queue_path, proj, {"completed": [], "blocked": []})
        self.assertIsNone(popped)
        messages = "\n".join(str(call.args[0]) for call in log_mock.call_args_list)
        self.assertIn("blocked-parent (blocked)", messages)
        self.assertIn("does-not-exist (missing)", messages)
        self.assertIn("self-child (self-dependency)", messages)

    def test_requeue_cli_resets_blocked_task_without_proxy_or_llm(self) -> None:
        repo_path = self.tmp / "repo"
        repo_path.mkdir()
        (repo_path / "tasks.json").write_text("[]\n", encoding="utf-8")
        self.queue_path.write_text(
            json.dumps(
                [
                    {
                        "task_id": "task-one",
                        "title": "Task One",
                        "status": "blocked",
                        "last_error": "checkout boom",
                    },
                    {"task_id": "already-pending", "title": "Pending", "status": "pending"},
                ]
            ),
            encoding="utf-8",
        )
        runner.save_json_atomic(
            self.state_path,
            {
                "projects": {
                    "demo": {
                        "last_status": "blocked:task-one",
                        "completed": [],
                        "blocked": [
                            {"task_id": "task-one", "issues": ["checkout boom"]},
                            {"task_id": "other-blocked", "issues": ["other"]},
                        ],
                    }
                },
                "daily_usage": {},
                "idle_notified": False,
            },
        )
        cfg_path = self.tmp / "projects.json"
        cfg_path.write_text(
            json.dumps({"queues_dir": str(self.queues), "projects": [self._proj()]}),
            encoding="utf-8",
        )
        with (
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path), "--project", "demo", "--requeue", "task-one"]),
            mock.patch.object(runner, "wait_for_proxy", side_effect=AssertionError("proxy should not start")),
            mock.patch.object(runner, "invoke_opencode", side_effect=AssertionError("LLM should not be called")),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(runner, "log") as log_mock,
        ):
            rc = runner.main()
        self.assertEqual(rc, 0)
        self.assertTrue(any("REQUEUED task 'task-one'" in str(c.args[0]) for c in log_mock.call_args_list))
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued[0]["status"], "pending")
        self.assertEqual(queued[0]["previous_error"], "checkout boom")
        self.assertNotIn("last_error", queued[0])
        self.assertEqual(queued[1]["status"], "pending")
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        blocked = saved["projects"]["demo"]["blocked"]
        self.assertEqual([b["task_id"] for b in blocked], ["other-blocked"])

        # Requeue an in_progress task preserves issues metadata as previous_error.
        self.queue_path.write_text(
            json.dumps([{"task_id": "running-one", "title": "Running", "status": "in_progress", "issues": ["needs work"]}]),
            encoding="utf-8",
        )
        with (
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path), "--project", "demo", "--requeue", "running-one"]),
            mock.patch.object(runner, "wait_for_proxy", side_effect=AssertionError("proxy should not start")),
            mock.patch.object(runner, "invoke_opencode", side_effect=AssertionError("LLM should not be called")),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(runner, "log"),
        ):
            rc2 = runner.main()
        self.assertEqual(rc2, 0)
        queued2 = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(queued2[0]["status"], "pending")
        self.assertEqual(queued2[0]["previous_error"], ["needs work"])
        self.assertNotIn("issues", queued2[0])

    def test_requeue_cli_missing_project_or_task_returns_nonzero(self) -> None:
        cfg_path = self.tmp / "projects.json"
        cfg_path.write_text(
            json.dumps({"queues_dir": str(self.queues), "projects": [self._proj()]}),
            encoding="utf-8",
        )
        self._write_queue([{"task_id": "known-task", "title": "Known", "status": "blocked"}])
        with (
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(runner, "log") as log_mock,
        ):
            with mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path), "--project", "missing", "--requeue", "known-task"]):
                rc_missing_project = runner.main()
            with mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path), "--project", "demo", "--requeue", "missing-task"]):
                rc_missing_task = runner.main()
        self.assertEqual(rc_missing_project, 2)
        self.assertEqual(rc_missing_task, 1)
        messages = "\n".join(str(call.args[0]) for call in log_mock.call_args_list)
        self.assertIn("project 'missing' not found", messages)
        self.assertIn("task 'missing-task' not found", messages)

    def test_requeue_preserves_queue_wrapper_and_unknown_fields(self) -> None:
        cfg_path = self.tmp / "projects.json"
        cfg_path.write_text(
            json.dumps({"queues_dir": str(self.queues), "projects": [self._proj()]}),
            encoding="utf-8",
        )
        wrapper = {
            "schema": 4,
            "meta": {"owner": "ops"},
            "tasks": [
                {
                    "task_id": "task-one",
                    "title": "Task One",
                    "status": "blocked",
                    "last_error": "boom",
                    "unknown_field": {"keep": True},
                },
                {"task_id": "task-two", "title": "Task Two", "status": "pending"},
            ],
        }
        runner.save_json_atomic(self.queue_path, wrapper)
        runner.save_json_atomic(
            self.state_path,
            {
                "projects": {
                    "demo": {
                        "last_status": "blocked:task-one",
                        "completed": [],
                        "blocked": [{"task_id": "task-one", "issues": ["boom"]}],
                    }
                },
                "daily_usage": {},
                "idle_notified": False,
            },
        )
        with (
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path), "--project", "demo", "--requeue", "task-one"]),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(runner, "log"),
        ):
            rc = runner.main()
        self.assertEqual(rc, 0)
        doc = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertIsInstance(doc, dict)
        self.assertEqual(doc["schema"], 4)
        self.assertEqual(doc["meta"], {"owner": "ops"})
        self.assertEqual([t["task_id"] for t in doc["tasks"]], ["task-one", "task-two"])
        requeued = doc["tasks"][0]
        self.assertEqual(requeued["status"], "pending")
        self.assertEqual(requeued["previous_error"], "boom")
        self.assertEqual(requeued["unknown_field"], {"keep": True})

    def test_recover_interrupted_state_preserves_wrapper_and_unknown_fields(self) -> None:
        wrapper = {
            "schema": 7,
            "meta": {"trace": "recover"},
            "tasks": [
                {
                    "task_id": "interrupted-one",
                    "title": "Interrupted",
                    "status": "in_progress",
                    "unknown_field": "keep",
                },
                {"task_id": "next-one", "title": "Next", "status": "pending", "extra": 5},
            ],
        }
        runner.save_json_atomic(self.queue_path, wrapper)
        proj = {"name": "demo", "path": str(self.tmp / "repo"), "branch": "staging"}
        state = {"projects": {"demo": {"completed": [], "blocked": []}}}
        runner.recover_interrupted_state([proj], {"queues_dir": str(self.queues)}, state, allow_dirty=False)
        doc = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertIsInstance(doc, dict)
        self.assertEqual(doc["schema"], 7)
        self.assertEqual(doc["meta"], {"trace": "recover"})
        first, second = doc["tasks"]
        self.assertEqual(first["status"], "pending")
        self.assertEqual(first["last_error"], "interrupted_before_completion")
        self.assertIn("recovered_at", first)
        self.assertEqual(first["unknown_field"], "keep")
        self.assertEqual(second["status"], "pending")
        self.assertEqual(second["extra"], 5)


class TestQueueStateReconcile(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.queues = self.tmp / "queues"
        self.queues.mkdir()
        self.queue_path = self.queues / "demo.json"
        self.state_path = self.tmp / "state" / "state.json"
        self.cfg_path = self.tmp / "projects.json"
        self.orig = (
            runner.LOGS_DIR,
            runner.STATE_PATH,
            runner.STATE_LOCK_PATH,
            runner.HISTORY_PATH,
        )
        runner.LOGS_DIR = self.tmp / "logs"
        runner.STATE_PATH = self.state_path
        runner.STATE_LOCK_PATH = self.state_path.with_name("state.lock")
        runner.HISTORY_PATH = self.state_path.with_name("history.jsonl")
        self.proj = {
            "name": "demo",
            "path": str(self.tmp / "repo"),
            "branch": "staging",
            "enabled": True,
        }
        self.cfg_path.write_text(
            json.dumps({"queues_dir": str(self.queues), "projects": [self.proj]}),
            encoding="utf-8",
        )

    def tearDown(self) -> None:
        runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH, runner.HISTORY_PATH = self.orig

    def _run_cli(self, argv: list[str]) -> tuple[int, str]:
        buf = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["runner.py", *argv]),
            mock.patch.object(runner, "wait_for_proxy", side_effect=AssertionError("proxy must not be checked")),
            mock.patch.object(runner, "check_proxy_health", side_effect=AssertionError("proxy must not be checked")),
            mock.patch.object(runner, "invoke_opencode", side_effect=AssertionError("LLM must not be called")),
            redirect_stdout(buf),
        ):
            rc = runner.main()
        return rc, buf.getvalue()

    def test_reconcile_dry_run_reports_chain_mcp_pending_blocked_conflict_without_side_effects(self) -> None:
        runner.save_json_atomic(
            self.queue_path,
            [
                {"task_id": "chain-mcp", "title": "Chain MCP", "status": "pending"},
                {"task_id": "orphan-run", "title": "Orphan Run", "status": "in_progress"},
            ],
        )
        runner.save_json_atomic(
            self.state_path,
            {
                "projects": {
                    "demo": {
                        "last_status": "blocked:chain-mcp",
                        "completed": [],
                        "blocked": [
                            {
                                "task_id": "chain-mcp",
                                "title": "Chain MCP",
                                "last_error": "old failure",
                                "issues": ["old failure"],
                            }
                        ],
                    }
                },
                "daily_usage": {},
                "idle_notified": False,
            },
        )
        queue_before = self.queue_path.read_text(encoding="utf-8")
        state_before = self.state_path.read_text(encoding="utf-8")
        rc, out = self._run_cli(["--config", str(self.cfg_path), "--reconcile"])
        self.assertEqual(rc, 1)
        self.assertIn("Queue/state reconcile (dry-run)", out)
        self.assertIn("pending-in-queue-but-state-blocked: chain-mcp: Chain MCP", out)
        self.assertIn("orphaned-in-progress: orphan-run: Orphan Run", out)
        self.assertIn("Dry-run only: no files were modified", out)
        self.assertEqual(self.queue_path.read_text(encoding="utf-8"), queue_before)
        self.assertEqual(self.state_path.read_text(encoding="utf-8"), state_before)
        self.assertFalse((self.tmp / "state" / "runner.lock").exists())

    def test_reconcile_apply_repairs_all_drift_and_is_idempotent(self) -> None:
        runner.save_json_atomic(
            self.queue_path,
            [
                {"task_id": "chain-mcp", "title": "Chain MCP", "status": "pending"},
                {
                    "task_id": "blocked-missing",
                    "title": "Blocked Missing",
                    "status": "blocked",
                    "last_error": "push failed",
                    "issues": ["push failed"],
                },
                {"task_id": "orphan-pending", "title": "Orphan Pending", "status": "in_progress"},
                {"task_id": "orphan-done", "title": "Orphan Done", "status": "in_progress"},
                {
                    "task_id": "done-queue",
                    "title": "Done Queue",
                    "status": "done",
                    "pushed": True,
                    "commit_msg": "feat: done queue",
                },
                {"task_id": "state-done", "title": "State Done", "status": "pending"},
            ],
        )
        runner.save_json_atomic(
            self.state_path,
            {
                "projects": {
                    "demo": {
                        "last_status": "coding:orphan-done",
                        "completed": [
                            {"task_id": "orphan-done", "title": "Orphan Done"},
                            {"task_id": "state-done", "title": "State Done"},
                        ],
                        "blocked": [
                            {
                                "task_id": "chain-mcp",
                                "title": "Chain MCP",
                                "last_error": "old failure",
                                "issues": ["old failure"],
                            }
                        ],
                    }
                },
                "daily_usage": {},
                "idle_notified": False,
            },
        )
        rc_dry, dry_out = self._run_cli(["--config", str(self.cfg_path), "--reconcile"])
        self.assertEqual(rc_dry, 1)
        for expected in (
            "pending-in-queue-but-state-blocked: chain-mcp",
            "blocked-in-queue-missing-from-state: blocked-missing",
            "orphaned-in-progress: orphan-pending",
            "orphaned-in-progress: orphan-done",
            "completed-mismatch (queue_done_missing_state): done-queue",
            "completed-mismatch (state_completed_queue_not_done): state-done",
        ):
            self.assertIn(expected, dry_out)

        rc_apply, apply_out = self._run_cli(
            ["--config", str(self.cfg_path), "--reconcile", "--apply"]
        )
        self.assertEqual(rc_apply, 0, apply_out)
        self.assertIn("Queue/state reconcile (apply)", apply_out)
        self.assertIn("repairs applied:", apply_out)
        saved_state = json.loads(self.state_path.read_text(encoding="utf-8"))
        pstate = saved_state["projects"]["demo"]
        blocked_ids = [b.get("task_id") for b in pstate["blocked"]]
        self.assertEqual(blocked_ids, ["blocked-missing"])
        blocked_entry = pstate["blocked"][0]
        self.assertEqual(blocked_entry["last_error"], "push failed")
        self.assertEqual(blocked_entry["issues"], ["push failed"])
        completed_ids = {c.get("task_id") for c in pstate["completed"]}
        self.assertEqual(completed_ids, {"orphan-done", "state-done", "done-queue"})

        queued = {t["task_id"]: t for t in json.loads(self.queue_path.read_text(encoding="utf-8"))}
        self.assertEqual(queued["chain-mcp"]["status"], "pending")
        self.assertEqual(queued["blocked-missing"]["status"], "blocked")
        self.assertEqual(queued["orphan-pending"]["status"], "pending")
        self.assertEqual(queued["orphan-pending"]["last_error"], "interrupted_before_completion")
        self.assertIn("recovered_at", queued["orphan-pending"])
        self.assertEqual(queued["orphan-done"]["status"], "done")
        self.assertEqual(queued["done-queue"]["status"], "done")
        self.assertEqual(queued["state-done"]["status"], "done")

        rc_clean, clean_out = self._run_cli(["--config", str(self.cfg_path), "--reconcile"])
        self.assertEqual(rc_clean, 0, clean_out)
        self.assertIn("status: clean", clean_out)


class TestParallelRepoWorkers(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.base = self.tmp / "base"
        self.base.mkdir()
        self.state_dir = self.tmp / "state"
        self.state_dir.mkdir()
        self.state_path = self.state_dir / "state.json"
        self.orig = (
            runner.BASE_DIR,
            runner.STATE_PATH,
            runner.STATE_LOCK_PATH,
            runner.STOP_SENTINEL,
            runner.LOGS_DIR,
        )
        self.old_term = signal.getsignal(signal.SIGTERM)
        self.old_int = signal.getsignal(signal.SIGINT)
        runner.BASE_DIR = self.base
        runner.STATE_PATH = self.state_path
        runner.STATE_LOCK_PATH = self.state_dir / "state.lock"
        runner.STOP_SENTINEL = self.state_dir / "stop.requested"
        runner.LOGS_DIR = self.tmp / "logs"
        runner._STOP_SIGNALED = False
        runner._STOP_EVENT.clear()
        runner._LAST_LOGGED_SKIP.clear()
        runner.save_json_atomic(
            self.state_path, {"projects": {}, "daily_usage": {}, "idle_notified": False}
        )

    def tearDown(self) -> None:
        signal.signal(signal.SIGTERM, self.old_term)
        signal.signal(signal.SIGINT, self.old_int)
        (
            runner.BASE_DIR,
            runner.STATE_PATH,
            runner.STATE_LOCK_PATH,
            runner.STOP_SENTINEL,
            runner.LOGS_DIR,
        ) = self.orig
        runner._STOP_SIGNALED = False
        runner._STOP_EVENT.clear()
        runner._LAST_LOGGED_SKIP.clear()
        if runner._STOP_PIPE is not None:
            runner._drain_fd(runner._STOP_PIPE[0])

    def _project(self, name: str) -> dict[str, object]:
        repo = self.tmp / f"repo-{name}"
        repo.mkdir(exist_ok=True)
        return {
            "name": name,
            "path": str(repo),
            "branch": "staging",
            "enabled": True,
            "test_cmd": "",
        }

    def _config(self, projects: list[dict[str, object]], **extra: object) -> pathlib.Path:
        cfg: dict[str, object] = {
            "min_free_disk_pct": 0,
            "max_calls_per_day": 0,
            "queue_only": True,
            "pause_between_tasks_sec": 0,
            "pause_when_idle_sec": 60,
            "log_retention_days": 0,
            "projects": projects,
        }
        cfg.update(extra)
        path = self.tmp / "projects.json"
        path.write_text(json.dumps(cfg), encoding="utf-8")
        return path

    def test_resolve_max_parallel_repos(self) -> None:
        self.assertEqual(runner.resolve_max_parallel_repos({}, None, 3), 1)
        self.assertEqual(runner.resolve_max_parallel_repos({}, 0, 3), 3)
        self.assertEqual(runner.resolve_max_parallel_repos({"max_parallel_repos": 0}, None, 4), 4)
        self.assertEqual(runner.resolve_max_parallel_repos({"max_parallel_repos": 2}, None, 4), 2)
        self.assertEqual(runner.resolve_max_parallel_repos({"max_parallel_repos": 1}, 3, 4), 3)
        self.assertEqual(runner.resolve_max_parallel_repos({"max_parallel_repos": 5}, None, 2), 2)
        self.assertEqual(runner.resolve_max_parallel_repos({"max_parallel_repos": -3}, None, 2), 1)

    def test_projects_example_has_max_parallel_repos_default(self) -> None:
        data = json.loads((ROOT / "projects.example.json").read_text(encoding="utf-8"))
        self.assertEqual(data.get("max_parallel_repos"), 1)

    def test_two_repos_overlap_when_max_parallel_repos_is_two(self) -> None:
        lock = threading.Lock()
        active = 0
        max_active = 0
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def fake_cycle(proj, cfg, state, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                barrier.wait(timeout=3)
                time.sleep(0.05)
            except BaseException as exc:
                errors.append(exc)
            finally:
                with lock:
                    active -= 1
            return "idle"

        cfg_path = self._config(
            [self._project("alpha"), self._project("beta")],
            max_parallel_repos=2,
        )
        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(runner, "run_project_cycle", side_effect=fake_cycle),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path), "--once"]),
        ):
            rc = runner.main()
        self.assertEqual(rc, 0)
        self.assertEqual(errors, [])
        self.assertEqual(max_active, 2)

    def test_cli_max_parallel_repos_overrides_config(self) -> None:
        lock = threading.Lock()
        active = 0
        max_active = 0
        barrier = threading.Barrier(2)

        def fake_cycle(proj, cfg, state, **kwargs):
            nonlocal active, max_active
            with lock:
                active += 1
                max_active = max(max_active, active)
            try:
                barrier.wait(timeout=3)
            finally:
                with lock:
                    active -= 1
            return "idle"

        # Config says sequential (1), CLI overrides to 2.
        cfg_path = self._config(
            [self._project("alpha"), self._project("beta")],
            max_parallel_repos=1,
        )
        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(runner, "run_project_cycle", side_effect=fake_cycle),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(
                sys,
                "argv",
                ["runner.py", "--config", str(cfg_path), "--once", "--max-parallel-repos", "2"],
            ),
        ):
            rc = runner.main()
        self.assertEqual(rc, 0)
        self.assertEqual(max_active, 2)

    def test_single_repo_worker_runs_tasks_strictly_fifo(self) -> None:
        cfg = {
            "queues_dir": str(self.tmp / "queues"),
            "queue_only": True,
            "pause_between_tasks_sec": 0,
            "min_free_disk_pct": 0,
        }
        tasks = ["task-1", "task-2", "task-3"]
        order: list[str] = []
        active = 0
        max_active = 0
        overlap = False
        lock = threading.Lock()

        def fake_cycle(proj, cfg, state, **kwargs):
            nonlocal active, max_active, overlap
            with lock:
                active += 1
                max_active = max(max_active, active)
                if active != 1:
                    overlap = True
                order.append(tasks.pop(0))
            time.sleep(0.01)
            with lock:
                active -= 1
                remaining = len(tasks)
            if remaining == 0:
                runner.STOP_SENTINEL.write_text("", encoding="utf-8")
            return "done"

        proj = self._project("demo")
        state: dict[str, object] = {"projects": {}, "daily_usage": {}, "idle_notified": False}
        coordinator = runner.RunCoordinator(["demo"], max_concurrency=1)
        with (
            mock.patch.object(runner, "run_project_cycle", side_effect=fake_cycle),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
        ):
            outcomes = runner.run_repo_worker(
                proj,
                cfg,
                state,
                no_push=True,
                allow_dirty=True,
                coordinator=coordinator,
                guard_paths=[self.tmp],
                watch_queues=False,
            )
        self.assertFalse(overlap)
        self.assertEqual(max_active, 1)
        self.assertEqual(order, ["task-1", "task-2", "task-3"])
        self.assertEqual(outcomes, ["done", "done", "done"])

    def test_repo_worker_restarts_after_fatal_exception_with_backoff(self) -> None:
        cfg = {
            "queues_dir": str(self.tmp / "queues"),
            "queue_only": True,
            "min_free_disk_pct": 0,
            "worker_restart_backoff_sec": 0.01,
            "worker_restart_max_backoff_sec": 0.04,
            "worker_max_restarts": 3,
        }
        proj = self._project("demo")
        state: dict[str, object] = {"projects": {}, "daily_usage": {}, "idle_notified": False}
        coordinator = runner.RunCoordinator(["demo"], max_concurrency=1)
        delays: list[float] = []

        def fake_wait(delay: float) -> bool:
            delays.append(delay)
            return False

        def fake_loop(proj, cfg, state, **kwargs):
            if fake_loop.calls == 0:
                fake_loop.calls += 1
                raise RuntimeError("worker crashed once")
            fake_loop.calls += 1
            return ["done"]

        fake_loop.calls = 0
        with (
            mock.patch.object(runner, "_run_repo_worker_loop", side_effect=fake_loop),
            mock.patch.object(runner, "_worker_wait_or_stop", side_effect=fake_wait),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
        ):
            outcomes = runner.run_repo_worker(
                proj,
                cfg,
                state,
                coordinator=coordinator,
                guard_paths=[self.tmp],
                watch_queues=False,
            )
        self.assertEqual(outcomes, ["done"])
        self.assertEqual(fake_loop.calls, 2)
        self.assertEqual(delays, [0.01])

    def test_repo_worker_bounded_backoff_then_propagates_fatal_error(self) -> None:
        cfg = {
            "queues_dir": str(self.tmp / "queues"),
            "queue_only": True,
            "min_free_disk_pct": 0,
            "worker_restart_backoff_sec": 0.01,
            "worker_restart_max_backoff_sec": 0.025,
            "worker_max_restarts": 2,
        }
        proj = self._project("demo")
        state: dict[str, object] = {"projects": {}, "daily_usage": {}, "idle_notified": False}
        delays: list[float] = []

        def fake_wait(delay: float) -> bool:
            delays.append(delay)
            return False

        with (
            mock.patch.object(
                runner, "_run_repo_worker_loop", side_effect=RuntimeError("persistent crash")
            ),
            mock.patch.object(runner, "_worker_wait_or_stop", side_effect=fake_wait),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
        ):
            with self.assertRaises(RuntimeError):
                runner.run_repo_worker(
                    proj,
                    cfg,
                    state,
                    guard_paths=[self.tmp],
                    watch_queues=False,
                )
        self.assertEqual(delays, [0.01, 0.02])

    def test_worker_stop_during_backoff_exits_cleanly(self) -> None:
        cfg = {
            "queues_dir": str(self.tmp / "queues"),
            "queue_only": True,
            "min_free_disk_pct": 0,
            "worker_restart_backoff_sec": 0.01,
        }
        proj = self._project("demo")
        state: dict[str, object] = {"projects": {}, "daily_usage": {}, "idle_notified": False}

        def fake_wait(delay: float) -> bool:
            return True

        with (
            mock.patch.object(runner, "_run_repo_worker_loop", side_effect=RuntimeError("crash")),
            mock.patch.object(runner, "_worker_wait_or_stop", side_effect=fake_wait),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
        ):
            outcomes = runner.run_repo_worker(
                proj,
                cfg,
                state,
                guard_paths=[self.tmp],
                watch_queues=False,
            )
        self.assertEqual(outcomes, [])

    def test_parallel_worker_fatal_error_exits_runner_nonzero_for_watchdog(self) -> None:
        cfg_path = self._config(
            [self._project("alpha"), self._project("beta")],
            max_parallel_repos=2,
        )
        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(
                runner, "run_repo_worker", side_effect=RuntimeError("worker thread died")
            ),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path)]),
        ):
            rc = runner.main()
        self.assertEqual(rc, 1)

    def test_stop_wakes_all_idle_workers_concurrently(self) -> None:
        cfg = {
            "queues_dir": str(self.tmp / "queues"),
            "queue_only": True,
            "pause_when_idle_sec": 60,
            "min_free_disk_pct": 0,
        }
        projects = [self._project("alpha"), self._project("beta"), self._project("gamma")]
        state: dict[str, object] = {"projects": {}, "daily_usage": {}, "idle_notified": False}
        coordinator = runner.RunCoordinator(
            [p["name"] for p in projects], max_concurrency=len(projects)
        )
        started = 0
        cv = threading.Condition()
        results: dict[str, list[str]] = {}
        errors: list[BaseException] = []

        def fake_cycle(proj, cfg, state, **kwargs):
            nonlocal started
            with cv:
                started += 1
                cv.notify_all()
            return "idle"

        def run_one(proj: dict[str, object]) -> None:
            try:
                results[str(proj["name"])] = runner.run_repo_worker(
                    proj,
                    cfg,
                    state,
                    no_push=True,
                    allow_dirty=True,
                    coordinator=coordinator,
                    guard_paths=[self.tmp],
                    watch_queues=True,
                )
            except BaseException as exc:
                errors.append(exc)

        with (
            mock.patch.object(runner, "run_project_cycle", side_effect=fake_cycle),
            mock.patch.object(runner, "notify_macos"),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
        ):
            threads = [
                threading.Thread(target=run_one, args=(p,), daemon=True) for p in projects
            ]
            for th in threads:
                th.start()
            with cv:
                self.assertTrue(cv.wait_for(lambda: started >= len(projects), timeout=5))
            time.sleep(0.1)
            t_signal = time.monotonic()
            runner._handle_stop_signal(signal.SIGTERM, None)
            for th in threads:
                th.join(timeout=5)
            elapsed = time.monotonic() - t_signal
        self.assertEqual(errors, [])
        for th in threads:
            self.assertFalse(th.is_alive())
        self.assertEqual(set(results), {"alpha", "beta", "gamma"})
        for name in results:
            self.assertEqual(results[name], ["idle"])
        self.assertLess(elapsed, 2.0)

    def test_max_tasks_parallel_halts_without_overshoot(self) -> None:
        lock = threading.Lock()
        calls: list[str] = []
        active = 0
        max_active = 0

        def fake_cycle(proj, cfg, state, **kwargs):
            nonlocal active, max_active
            with lock:
                calls.append(str(proj["name"]))
                active += 1
                max_active = max(max_active, active)
            time.sleep(0.1)
            with lock:
                active -= 1
            return "done"

        projects = [self._project(n) for n in ("alpha", "beta", "gamma", "delta")]
        cfg_path = self._config(
            projects,
            max_parallel_repos=2,
            max_tasks_per_run=2,
        )
        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(runner, "run_project_cycle", side_effect=fake_cycle),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path)]),
        ):
            rc = runner.main()
        self.assertEqual(rc, runner.EXIT_MAX_TASKS)
        self.assertEqual(len(calls), 2)
        self.assertLessEqual(max_active, 2)

    def test_idle_notification_fires_once_after_all_workers_idle(self) -> None:
        lock = threading.Lock()
        calls: dict[str, int] = {}
        idle_times: dict[str, float] = {}
        notifications: list[tuple[float, str, str]] = []

        def fake_cycle(proj, cfg, state, **kwargs):
            name = str(proj["name"])
            with lock:
                n = calls.get(name, 0)
                calls[name] = n + 1
            if n == 0:
                time.sleep(0.25 if name == "alpha" else 0.05)
                return "done"
            with lock:
                idle_times[name] = time.monotonic()
            return "idle"

        def fake_notify(title: str, message: str) -> None:
            with lock:
                notifications.append((time.monotonic(), title, message))
            runner.STOP_SENTINEL.write_text("", encoding="utf-8")

        cfg_path = self._config(
            [self._project("alpha"), self._project("beta")],
            max_parallel_repos=2,
        )
        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(runner, "run_project_cycle", side_effect=fake_cycle),
            mock.patch.object(runner, "notify_macos", side_effect=fake_notify),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path)]),
        ):
            rc = runner.main()
        self.assertEqual(rc, 0)
        self.assertEqual(len(notifications), 1)
        notify_time, title, _message = notifications[0]
        self.assertEqual(title, "Orchestrator")
        self.assertEqual(set(idle_times), {"alpha", "beta"})
        self.assertGreaterEqual(notify_time, max(idle_times.values()))
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(saved["idle_notified"])

    def test_sequential_retry_later_uses_short_backoff_without_idle_notification(self) -> None:
        cfg_path = self._config(
            [self._project("alpha")],
            pause_between_tasks_sec=1,
            pause_when_idle_sec=900,
            retry_backoff_sec=2,
            retry_backoff_max_sec=30,
        )
        waits: list[int] = []
        notifications: list[tuple[str, str]] = []

        def fake_wait(wait_sec, watch_paths, watch_queues=True):
            waits.append(int(wait_sec))
            return True

        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(runner, "run_project_cycle", return_value="retry_later"),
            mock.patch.object(
                runner, "notify_macos", side_effect=lambda *a: notifications.append(a)
            ),
            mock.patch.object(runner, "wait_for_queue_or_stop", side_effect=fake_wait),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path)]),
        ):
            rc = runner.main()
        self.assertEqual(rc, 0)
        # First wait is the between-project active pause (1s); the pass wait is
        # the short retry backoff (2s), not the 900s idle wait.
        self.assertEqual(waits, [1, 2])
        self.assertEqual(notifications, [])
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertFalse(saved.get("idle_notified"))

    def test_sequential_all_idle_uses_idle_wait_and_notifies(self) -> None:
        cfg_path = self._config(
            [self._project("alpha")],
            pause_between_tasks_sec=15,
            pause_when_idle_sec=900,
            retry_backoff_sec=2,
        )
        waits: list[int] = []
        notifications: list[tuple[str, str]] = []

        def fake_wait(wait_sec, watch_paths, watch_queues=True):
            waits.append(int(wait_sec))
            return True

        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(runner, "run_project_cycle", return_value="skip"),
            mock.patch.object(
                runner, "notify_macos", side_effect=lambda *a: notifications.append(a)
            ),
            mock.patch.object(runner, "wait_for_queue_or_stop", side_effect=fake_wait),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path)]),
        ):
            rc = runner.main()
        self.assertEqual(rc, 0)
        self.assertEqual(waits, [900])
        self.assertEqual(len(notifications), 1)
        saved = json.loads(self.state_path.read_text(encoding="utf-8"))
        self.assertTrue(saved["idle_notified"])

    def test_sequential_retry_backoff_wakes_promptly_on_stop(self) -> None:
        cfg_path = self._config(
            [self._project("alpha")],
            pause_between_tasks_sec=15,
            pause_when_idle_sec=900,
            retry_backoff_sec=60,
        )

        def request_stop() -> None:
            time.sleep(0.2)
            runner.STOP_SENTINEL.write_text("", encoding="utf-8")

        th = threading.Thread(target=request_stop, daemon=True)
        th.start()
        t0 = time.monotonic()
        with (
            mock.patch.object(runner, "wait_for_proxy", return_value=True),
            mock.patch.object(runner, "recover_interrupted_state"),
            mock.patch.object(runner, "run_project_cycle", return_value="error"),
            mock.patch.object(runner, "notify_macos"),
            mock.patch.dict(os.environ, {"AO_NO_STDOUT_LOG": "1"}),
            mock.patch.object(sys, "argv", ["runner.py", "--config", str(cfg_path)]),
        ):
            rc = runner.main()
        elapsed = time.monotonic() - t0
        th.join(timeout=2)
        self.assertEqual(rc, 0)
        self.assertLess(elapsed, 5.0)


class TestHistoryStats(unittest.TestCase):
    def test_append_run_history_writes_single_compact_json_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "nested" / "history.jsonl"
            entry = {
                "timestamp": "2026-01-01T00:00:00+00:00",
                "project": "demo",
                "task_id": "t1",
                "outcome": "done",
                "rounds": 1,
            }
            runner.append_run_history(entry, path=path)
            runner.append_run_history({**entry, "task_id": "t2"}, path=path)
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 2)
            self.assertEqual(json.loads(lines[0]), entry)
            self.assertNotIn(" " * 2, lines[0])
            self.assertTrue(path.with_name("history.jsonl.lock").exists())

    def test_append_run_history_concurrent_writes_do_not_interleave(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "history.jsonl"
            errors: list[BaseException] = []

            def worker(idx: int) -> None:
                try:
                    for j in range(10):
                        runner.append_run_history(
                            {"project": "demo", "task_id": f"t{idx}-{j}", "outcome": "done", "rounds": 1},
                            path=path,
                        )
                except BaseException as exc:  # pragma: no cover - failure signal
                    errors.append(exc)

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(errors, [])
            lines = path.read_text(encoding="utf-8").splitlines()
            self.assertEqual(len(lines), 40)
            parsed = [json.loads(line) for line in lines]
            self.assertEqual({p["task_id"] for p in parsed}, {f"t{i}-{j}" for i in range(4) for j in range(10)})

    def test_summarize_history_skips_malformed_and_computes_exact_math(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "history.jsonl"
            rows = [
                {"project": "alpha", "task_id": "a1", "outcome": "done", "rounds": 1, "duration_sec": 10},
                {"project": "alpha", "task_id": "a2", "outcome": "done", "rounds": 2, "duration_sec": 20},
                {"project": "alpha", "task_id": "a3", "outcome": "blocked", "rounds": 3, "duration_sec": 30},
                {"project": "alpha", "task_id": "a4", "outcome": "retry_later", "rounds": 1, "duration_sec": 5},
                {"project": "beta", "task_id": "b1", "outcome": "done", "rounds": 1, "duration_sec": 4},
            ]
            raw_lines = [json.dumps(r) for r in rows]
            raw_lines.insert(1, "")
            raw_lines.insert(2, "{not valid json")
            raw_lines.append("[]")
            raw_lines.append(json.dumps({"project": "alpha", "outcome": "weird", "rounds": 9}))
            raw_lines.append("   ")
            path.write_text("\n".join(raw_lines) + "\n", encoding="utf-8")

            summary = runner.summarize_history(path=path)
            overall = summary["overall"]
            self.assertEqual(overall["done"], 3)
            self.assertEqual(overall["blocked"], 1)
            self.assertEqual(overall["retry_later"], 1)
            self.assertAlmostEqual(overall["avg_rounds"], (1 + 2 + 3 + 1 + 1) / 5)
            self.assertAlmostEqual(overall["avg_duration_sec"], (10 + 20 + 30 + 5 + 4) / 5)
            self.assertAlmostEqual(overall["first_pass_approval_rate"], 2 / 3)

            alpha = summary["projects"]["alpha"]
            self.assertEqual((alpha["done"], alpha["blocked"], alpha["retry_later"]), (2, 1, 1))
            self.assertAlmostEqual(alpha["avg_rounds"], (1 + 2 + 3 + 1) / 4)
            self.assertAlmostEqual(alpha["avg_duration_sec"], (10 + 20 + 30 + 5) / 4)
            self.assertAlmostEqual(alpha["first_pass_approval_rate"], 0.5)

            beta = summary["projects"]["beta"]
            self.assertEqual((beta["done"], beta["blocked"], beta["retry_later"]), (1, 0, 0))
            self.assertAlmostEqual(beta["avg_rounds"], 1.0)
            self.assertAlmostEqual(beta["avg_duration_sec"], 4.0)
            self.assertAlmostEqual(beta["first_pass_approval_rate"], 1.0)

    def test_summarize_history_missing_file_is_empty(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            summary = runner.summarize_history(path=pathlib.Path(tmp) / "missing.jsonl")
        self.assertEqual(summary["projects"], {})
        self.assertEqual(summary["overall"]["done"], 0)
        self.assertEqual(summary["overall"]["first_pass_approval_rate"], 0.0)

    def test_stats_flag_prints_summary_without_lock_or_proxy(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            t = pathlib.Path(tmp)
            hist = t / "history.jsonl"
            with hist.open("w", encoding="utf-8") as fh:
                fh.write(
                    json.dumps(
                        {
                            "project": "demo",
                            "task_id": "done-one",
                            "outcome": "done",
                            "rounds": 1,
                            "duration_sec": 2.0,
                        }
                    )
                    + "\n"
                )
                fh.write("{broken\n")
                fh.write(
                    json.dumps(
                        {
                            "project": "demo",
                            "task_id": "blocked-one",
                            "outcome": "blocked",
                            "rounds": 3,
                            "duration_sec": 4.0,
                        }
                    )
                    + "\n"
                )
            orig_history = runner.HISTORY_PATH
            runner.HISTORY_PATH = hist
            try:
                buf = io.StringIO()
                with (
                    mock.patch.object(sys, "argv", ["runner.py", "--stats"]),
                    mock.patch.object(runner, "wait_for_proxy", side_effect=AssertionError("proxy must not be checked")),
                    mock.patch.object(runner, "check_proxy_health", side_effect=AssertionError("proxy must not be checked")),
                    redirect_stdout(buf),
                ):
                    rc = runner.main()
                self.assertEqual(rc, 0)
                output = buf.getvalue()
                self.assertIn("Overall", output)
                self.assertIn("demo", output)
                self.assertIn("done=1", output)
                self.assertIn("blocked=1", output)
                self.assertIn("first_pass_approval_rate=1.00", output)
                self.assertFalse((t / "state" / "runner.lock").exists())

                buf_json = io.StringIO()
                with (
                    mock.patch.object(sys, "argv", ["runner.py", "--stats", "--json"]),
                    redirect_stdout(buf_json),
                ):
                    rc_json = runner.main()
                self.assertEqual(rc_json, 0)
                parsed = json.loads(buf_json.getvalue())
                self.assertEqual(parsed["overall"]["done"], 1)
                self.assertEqual(parsed["overall"]["blocked"], 1)
                self.assertEqual(parsed["projects"]["demo"]["avg_rounds"], 2.0)
                self.assertEqual(parsed["projects"]["demo"]["avg_duration_sec"], 3.0)
                self.assertEqual(parsed["projects"]["demo"]["first_pass_approval_rate"], 1.0)
            finally:
                runner.HISTORY_PATH = orig_history




class TestTimeoutsEarlyAbortAndStopAwareWaits(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo = self.tmp / "demo-repo"
        self.repo.mkdir()
        self.logs = self.tmp / "logs"
        self.logs.mkdir()
        self.orig = (
            runner.LOGS_DIR,
            runner.STATE_PATH,
            runner.STATE_LOCK_PATH,
            runner.STOP_SENTINEL,
            runner.OPENCODE_BIN,
        )
        runner.LOGS_DIR = self.logs
        runner.STATE_PATH = self.tmp / "state" / "state.json"
        runner.STATE_LOCK_PATH = self.tmp / "state" / "state.lock"
        runner.STOP_SENTINEL = self.tmp / "state" / "stop.requested"
        runner._STOP_SIGNALED = False
        runner._STOP_EVENT.clear()
        self.addCleanup(self._restore_runner)

    def _restore_runner(self) -> None:
        (
            runner.LOGS_DIR,
            runner.STATE_PATH,
            runner.STATE_LOCK_PATH,
            runner.STOP_SENTINEL,
            runner.OPENCODE_BIN,
        ) = self.orig
        runner._STOP_SIGNALED = False
        runner._STOP_EVENT.clear()

    def _state(self) -> dict:
        return {"projects": {}, "daily_usage": {}, "model_cooldowns": {}}

    def _fake_opencode_script(self, body: str) -> pathlib.Path:
        script = self.tmp / "fake-opencode"
        script.write_text("#!/bin/sh\n" + body, encoding="utf-8")
        script.chmod(0o755)
        return script

    def test_resolve_role_timeout_precedence_and_defaults(self) -> None:
        self.assertEqual(runner.resolve_role_timeout_sec({}, "coder"), 900)
        self.assertEqual(runner.resolve_role_timeout_sec({}, "reviewer"), 300)
        self.assertEqual(runner.resolve_role_timeout_sec({}, "orchestrator"), 300)
        self.assertEqual(
            runner.resolve_role_timeout_sec({}, None), runner.DEFAULT_OPENCODE_TIMEOUT_SEC
        )
        # Explicit opencode_timeout_sec is the fallback when no role key is set.
        self.assertEqual(runner.resolve_role_timeout_sec({"opencode_timeout_sec": 42}, "coder"), 42)
        self.assertEqual(runner.resolve_role_timeout_sec({"opencode_timeout_sec": 42}, "reviewer"), 42)
        # Role key wins over opencode_timeout_sec; project wins over global.
        cfg = {
            "opencode_timeout_sec": 42,
            "coder_timeout_sec": 11,
            "reviewer_timeout_sec": 12,
            "orchestrator_timeout_sec": 13,
        }
        self.assertEqual(runner.resolve_role_timeout_sec(cfg, "coder"), 11)
        self.assertEqual(runner.resolve_role_timeout_sec(cfg, "reviewer"), 12)
        self.assertEqual(runner.resolve_role_timeout_sec(cfg, "orchestrator"), 13)
        self.assertEqual(
            runner.resolve_role_timeout_sec(cfg, "coder", {"coder_timeout_sec": 7}), 7
        )
        self.assertEqual(runner.resolve_role_timeout_sec({"coder_timeout_sec": 0}, "coder"), 1)

    def test_invoke_opencode_passes_resolved_role_timeout(self) -> None:
        fake = subprocess.CompletedProcess([], 0, "ok\n", "")
        cases = [
            ("ao-coder", {"coder_timeout_sec": 123}, 123),
            ("ao-reviewer", {"reviewer_timeout_sec": 45}, 45),
            ("ao-orchestrator", {"orchestrator_timeout_sec": 67}, 67),
            ("ao-coder", {}, 900),
            ("ao-reviewer", {}, 300),
            ("ao-orchestrator", {}, 300),
            ("ao-coder", {"opencode_timeout_sec": 77}, 77),
        ]
        for agent, overrides, expected_timeout in cases:
            with self.subTest(agent=agent, overrides=overrides):
                cfg = {"primary_model": "m-primary", "fallback_models": [], **overrides}
                with mock.patch.object(runner, "run_cmd", return_value=fake) as run_mock:
                    ok, _, _ = runner.invoke_opencode(
                        self.repo, agent, "prompt", cfg, self._state(), f"timeout-{agent}"
                    )
                self.assertTrue(ok)
                self.assertEqual(run_mock.call_args.args[2], expected_timeout)

    def test_process_group_timeout_kills_child_processes(self) -> None:
        pidfile = self.tmp / "child.pid"
        script = self._fake_opencode_script(
            f"sleep 60 &\necho $! > {pidfile}\nwait\n"
        )
        t0 = time.monotonic()
        with self.assertRaises(subprocess.TimeoutExpired) as caught:
            runner.run_cmd([str(script)], self.repo, timeout=0.5)
        self.assertLess(time.monotonic() - t0, 5.0)
        self.assertTrue(pidfile.exists())
        child_pid = int(pidfile.read_text(encoding="utf-8").strip())
        alive = True
        deadline = time.monotonic() + 3.0
        while time.monotonic() < deadline:
            try:
                os.kill(child_pid, 0)
            except ProcessLookupError:
                alive = False
                break
            except PermissionError:
                pass
            time.sleep(0.05)
        self.assertFalse(alive, f"child process {child_pid} lingered after timeout")
        self.assertEqual(caught.exception.cmd, [str(script)])

    def test_early_abort_detector_requires_repeated_patterns(self) -> None:
        self.assertFalse(runner.should_abort_rate_limited_output("HTTP 429 rate limit exceeded"))
        self.assertTrue(
            runner.should_abort_rate_limited_output(
                "HTTP 429 rate limit exceeded\nHTTP 429 rate limit exceeded\nHTTP 429 rate limit exceeded"
            )
        )
        self.assertTrue(runner.should_abort_rate_limited_output("fail-fast\nfail-fast\nfail-fast"))
        self.assertEqual(runner.count_rate_limit_abort_hits("429\n429\nok"), 2)
        self.assertTrue(runner.should_abort_rate_limited_output("429\n429", threshold=2))

    def test_run_cmd_early_aborts_on_repeated_rate_limit_output(self) -> None:
        code = (
            "import time\n"
            "for _ in range(30):\n"
            "    print('HTTP 429 rate limit exceeded', flush=True)\n"
            "    time.sleep(0.03)\n"
            "time.sleep(30)\n"
        )
        t0 = time.monotonic()
        proc = runner.run_cmd(
            [sys.executable, "-c", code],
            self.repo,
            timeout=20,
            early_abort=lambda text: runner.should_abort_rate_limited_output(text, 3),
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(getattr(proc, "early_aborted", False))
        self.assertLess(elapsed, 8.0)
        self.assertIn("429", proc.stdout)

    def test_invoke_early_abort_falls_back_to_next_model(self) -> None:
        counter = self.tmp / "calls.txt"
        script = self._fake_opencode_script(
            f"counter={counter}\n"
            "n=0\n"
            "[ -f \"$counter\" ] && n=$(cat \"$counter\")\n"
            "n=$((n+1))\n"
            "echo \"$n\" > \"$counter\"\n"
            "if [ \"$n\" -eq 1 ]; then\n"
            "  i=0\n"
            "  while [ \"$i\" -lt 20 ]; do\n"
            "    echo 'HTTP 429 rate limit exceeded (fail-fast)' >&2\n"
            "    i=$((i+1))\n"
            "    sleep 0.02\n"
            "  done\n"
            "  sleep 30\n"
            "fi\n"
            "echo ok\n"
        )
        runner.OPENCODE_BIN = str(script)
        cfg = {
            "primary_model": "m-primary",
            "fallback_models": ["m-fallback"],
            "coder_timeout_sec": 10,
            "fallback_cooldown_sec": 60,
        }
        t0 = time.monotonic()
        ok, out, used_model = runner.invoke_opencode(
            self.repo, "ao-coder", "prompt", cfg, self._state(), "early-fallback"
        )
        elapsed = time.monotonic() - t0
        self.assertTrue(ok)
        self.assertEqual(used_model, "m-fallback")
        self.assertIn("ok", out)
        self.assertLess(elapsed, 5.0)

    def test_invoke_early_abort_writes_step_log(self) -> None:
        script = self._fake_opencode_script(
            "i=0\n"
            "while [ \"$i\" -lt 20 ]; do\n"
            "  echo 'HTTP 429 rate limit exceeded (fail-fast)' >&2\n"
            "  i=$((i+1))\n"
            "  sleep 0.02\n"
            "done\n"
            "sleep 30\n"
        )
        runner.OPENCODE_BIN = str(script)
        cfg = {
            "primary_model": "m-only",
            "fallback_models": [],
            "coder_timeout_sec": 10,
            "rate_limit_retries": 0,
            "fallback_cooldown_sec": 60,
        }
        t0 = time.monotonic()
        ok, _, _ = runner.invoke_opencode(
            self.repo, "ao-coder", "prompt", cfg, self._state(), "early-log"
        )
        self.assertFalse(ok)
        self.assertLess(time.monotonic() - t0, 5.0)
        step_log = self.logs / "demo-repo-early-log.log"
        self.assertTrue(step_log.exists())
        text = step_log.read_text(encoding="utf-8")
        self.assertIn("AGENT: ao-coder", text)
        self.assertIn("EARLY_ABORT", text)
        self.assertIn("429", text)

    def test_invoke_timeout_kills_group_and_writes_step_log(self) -> None:
        script = self._fake_opencode_script("echo 'partial output before hang'\nsleep 30\n")
        runner.OPENCODE_BIN = str(script)
        cfg = {
            "primary_model": "m-timeout",
            "fallback_models": [],
            "coder_timeout_sec": 1,
            "rate_limit_retries": 0,
            "fallback_cooldown_sec": 60,
        }
        t0 = time.monotonic()
        ok, out, _ = runner.invoke_opencode(
            self.repo, "ao-coder", "prompt", cfg, self._state(), "timeout-log"
        )
        elapsed = time.monotonic() - t0
        self.assertFalse(ok)
        self.assertLess(elapsed, 6.0)
        self.assertIn("Timed out after 1s", out)
        step_log = self.logs / "demo-repo-timeout-log.log"
        self.assertTrue(step_log.exists())
        text = step_log.read_text(encoding="utf-8")
        self.assertIn("AGENT: ao-coder", text)
        self.assertIn("MODEL: m-timeout", text)
        self.assertIn("RC: timeout", text)
        self.assertIn("TIMEOUT_SEC: 1", text)
        self.assertIn("partial output before hang", text)

    def test_invoke_rate_limit_wait_interrupted_by_stop_sentinel(self) -> None:
        cfg = {
            "primary_model": "m-primary",
            "fallback_models": [],
            "coder_timeout_sec": 5,
            "rate_limit_retries": 3,
            "rate_limit_wait_max_sec": 600,
            "fallback_cooldown_sec": 300,
        }
        rate_limited = subprocess.CompletedProcess([], 1, "HTTP 429 rate limit exceeded", "")
        runner.STOP_SENTINEL.parent.mkdir(parents=True, exist_ok=True)

        def request_stop() -> None:
            time.sleep(0.2)
            runner.STOP_SENTINEL.write_text("", encoding="utf-8")

        th = threading.Thread(target=request_stop, daemon=True)
        th.start()
        t0 = time.monotonic()
        with mock.patch.object(runner, "run_cmd", return_value=rate_limited):
            ok, _, _ = runner.invoke_opencode(
                self.repo, "ao-coder", "prompt", cfg, self._state(), "stop-wait"
            )
        elapsed = time.monotonic() - t0
        th.join(timeout=2)
        self.assertFalse(ok)
        self.assertLess(elapsed, 3.0)

    def test_invoke_quota_and_context_errors_skip_429_cooldown_and_wait(self) -> None:
        cfg = {
            "primary_model": "m-primary",
            "fallback_models": ["m-fb"],
            "coder_timeout_sec": 5,
            "rate_limit_retries": 2,
            "rate_limit_wait_max_sec": 900,
            "fallback_cooldown_sec": 300,
            "quota_cooldown_sec": 3600,
        }
        quota = subprocess.CompletedProcess([], 1, "Quota Exceeded for model", "")
        ok_proc = subprocess.CompletedProcess([], 0, "ok\n", "")
        state = self._state()
        with mock.patch.object(
            runner, "run_cmd", side_effect=[quota, ok_proc]
        ) as run_mock, mock.patch.object(runner, "sleep_or_stop") as sleep_mock:
            ok, _, used_model = runner.invoke_opencode(
                self.repo, "ao-coder", "prompt", cfg, state, "quota-fallback"
            )
        self.assertTrue(ok)
        self.assertEqual(used_model, "m-fb")
        self.assertEqual(run_mock.call_count, 2)
        sleep_mock.assert_not_called()
        self.assertNotIn("m-primary", state.get("model_cooldowns", {}))
        self.assertIn("m-primary", state.get("model_quota_cooldowns", {}))

        # All models quota-exhausted: no 429 wait/retry loop on the next call.
        state2 = self._state()
        state2["model_quota_cooldowns"] = {"m-primary": time.time() + 600}
        cfg_single = {**cfg, "fallback_models": []}
        with mock.patch.object(runner, "run_cmd") as run_mock2, mock.patch.object(
            runner, "sleep_or_stop"
        ) as sleep_mock2:
            ok2, out2, _ = runner.invoke_opencode(
                self.repo, "ao-coder", "prompt", cfg_single, state2, "quota-exhausted"
            )
        self.assertFalse(ok2)
        self.assertEqual(run_mock2.call_count, 0)
        self.assertNotIn("429 rate-limit", out2)
        sleep_mock2.assert_not_called()

        context = subprocess.CompletedProcess(
            [],
            1,
            "Request too large for model `m-primary` on tokens per minute (TPM): Limit 8000",
            "",
        )
        state3 = self._state()
        with mock.patch.object(runner, "run_cmd", return_value=context) as run_mock3, mock.patch.object(
            runner, "sleep_or_stop"
        ) as sleep_mock3:
            ok3, _, _ = runner.invoke_opencode(
                self.repo, "ao-coder", "prompt", cfg_single, state3, "context-size"
            )
        self.assertFalse(ok3)
        self.assertEqual(run_mock3.call_count, 1)
        sleep_mock3.assert_not_called()
        self.assertEqual(state3.get("model_cooldowns", {}), {})

    def test_poll_pr_checks_stop_interrupts_sleep_and_poll_is_clamped(self) -> None:
        self.assertEqual(runner.resolve_pr_ci_config({"ci_poll_sec": 0}, {}, {})["ci_poll_sec"], 1)
        self.assertEqual(runner.resolve_pr_ci_config({"ci_poll_sec": -5}, {}, {})["ci_poll_sec"], 1)
        pending = subprocess.CompletedProcess(
            [], 0, json.dumps([{"name": "tests", "state": "PENDING", "bucket": "pending"}]), ""
        )
        # poll_sec=0 is clamped to 1s and passed to the stop-aware wait helper.
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=pending
        ), mock.patch.object(runner, "sleep_or_stop", return_value=True) as wait_mock:
            status, detail = runner.poll_pr_checks(self.repo, "feature", 60, 0)
        self.assertEqual(status, "stopped")
        self.assertIn("stop", detail)
        self.assertEqual(wait_mock.call_args.args[0], 1)

        runner.STOP_SENTINEL.parent.mkdir(parents=True, exist_ok=True)

        def request_stop() -> None:
            time.sleep(0.2)
            runner.STOP_SENTINEL.write_text("", encoding="utf-8")

        th = threading.Thread(target=request_stop, daemon=True)
        th.start()
        t0 = time.monotonic()
        with mock.patch.object(runner.shutil, "which", return_value="/usr/bin/gh"), mock.patch.object(
            runner, "run_cmd", return_value=pending
        ):
            status2, detail2 = runner.poll_pr_checks(self.repo, "feature", 60, 1)
        elapsed = time.monotonic() - t0
        th.join(timeout=2)
        self.assertEqual(status2, "stopped")
        self.assertIn("stop", detail2)
        self.assertLess(elapsed, 3.0)

    def test_sleep_or_stop_interruptible_by_event(self) -> None:
        def set_event() -> None:
            time.sleep(0.1)
            runner._STOP_EVENT.set()

        th = threading.Thread(target=set_event, daemon=True)
        th.start()
        t0 = time.monotonic()
        stopped = runner.sleep_or_stop(10)
        elapsed = time.monotonic() - t0
        th.join(timeout=2)
        self.assertTrue(stopped)
        self.assertLess(elapsed, 2.0)


if __name__ == "__main__":
    unittest.main()
