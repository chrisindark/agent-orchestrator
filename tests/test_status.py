from __future__ import annotations

import contextlib
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import preview  # noqa: E402
import runner  # noqa: E402


def _git(repo: pathlib.Path, *args: str) -> None:
    subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    )


class StatusFixture(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.tmp = pathlib.Path(self._tmp.name)
        self.repo = self.tmp / "demo-repo"
        self.repo.mkdir()
        _git(self.repo, "init", "-b", "staging")
        _git(self.repo, "config", "user.email", "test@example.com")
        _git(self.repo, "config", "user.name", "Test")
        (self.repo / "README.md").write_text("demo\n", encoding="utf-8")
        _git(self.repo, "add", ".")
        _git(self.repo, "commit", "-m", "init")
        self.queues_dir = self.tmp / "queues"
        self.queues_dir.mkdir()
        self.queue_path = self.queues_dir / "demo.json"
        self.state_path = self.tmp / "state.json"
        self.logs_dir = self.tmp / "logs"
        self.logs_dir.mkdir()
        (self.logs_dir / "runner.log").write_text(
            "\n".join(f"line {i}" for i in range(1, 21)) + "\n", encoding="utf-8"
        )
        self.queue_path.write_text(
            json.dumps(
                [
                    {"task_id": "p1", "title": "Pending one", "status": "pending"},
                    {"task_id": "blocked-task", "title": "Pending but blocked", "status": "pending"},
                    {"task_id": "running", "title": "Running task", "status": "in_progress"},
                    {"task_id": "blk", "title": "Blocked task", "status": "blocked"},
                    {"task_id": "done-task", "title": "Done task", "status": "done"},
                ]
            ),
            encoding="utf-8",
        )
        self.state = {
            "idle_notified": False,
            "projects": {
                "demo": {
                    "last_status": "reviewing:p1:r1",
                    "active_task": {"task_id": "p1", "round": 2},
                    "completed": [{"task_id": "done-task"}],
                    "blocked": [{"task_id": "blocked-task"}, {"task_id": "blk"}],
                }
            },
            "daily_usage": {
                "2026-01-02": {"total_calls": 5, "opencode_free_calls": 1}
            },
        }
        self.state_path.write_text(json.dumps(self.state), encoding="utf-8")
        self.cfg = {
            "primary_model": "tokenrouter-local/demo-free",
            "queues_dir": str(self.queues_dir),
            "projects": [
                {
                    "name": "demo",
                    "path": str(self.repo),
                    "branch": "staging",
                    "enabled": True,
                    "notes": "Clean staging branch.",
                }
            ],
        }

    def _config_path(self, cfg: dict | None = None) -> pathlib.Path:
        path = self.tmp / "projects.json"
        path.write_text(json.dumps(cfg or self.cfg), encoding="utf-8")
        return path


def _health() -> dict:
    return {
        "ok": True,
        "uptime_sec": 120.4,
        "total_requests": 20,
        "total_success": 17,
        "total_retries": 4,
        "consecutive_retries": 1,
        "total_retry_sleep_sec": 7.5,
        "last_retry_wait_sec": 1.25,
        "in_flight": 1,
        "queued": 2,
        "tokens_total": 999,
        "providers": {
            "tokenrouter": {
                "configured": True,
                "key_count": 2,
                "total_requests": 20,
                "total_success": 17,
                "total_429": 3,
                "cooldown_remaining_sec": 0.0,
                "model_cooldowns": {"demo-model": 12.5},
                "keys": [
                    {"key": "tok…1111", "cooldown_remaining_sec": 0.0, "in_flight": True,
                     "total_requests": 10, "total_success": 10, "total_429": 0},
                    {"key": "tok…2222", "cooldown_remaining_sec": 12.3, "in_flight": False,
                     "total_requests": 10, "total_success": 7, "total_429": 3},
                ],
            }
        },
    }


class TestStatusHelpers(StatusFixture):
    def test_queue_counts_and_pending_blocked_conflict_not_hidden(self) -> None:
        proj = self.cfg["projects"][0]
        queue = preview.collect_queue_counts(proj, self.cfg)
        self.assertEqual(
            queue["counts"],
            {"pending": 2, "in_progress": 1, "blocked": 1, "done": 1},
        )
        self.assertEqual(queue["total"], 5)
        self.assertEqual(queue["path"], str(self.queue_path))
        report = preview.collect_status_report(
            self.cfg,
            self.state,
            projects=[proj],
            processes=preview.summarize_processes("111"),
            proxy_health=None,
            logs_dir=self.logs_dir,
            check_git=False,
            check_guard=False,
        )
        item = report["projects"][0]
        self.assertIn(
            "pending-in-queue-but-state-blocked: blocked-task: Pending but blocked",
            item["conflicts"],
        )
        self.assertTrue(item["drift"])
        self.assertTrue(report["reconcile"]["had_drift"])
        self.assertEqual(report["reconcile"]["finding_count"], len(item["conflicts"]))
        self.assertEqual(item["queue"]["counts"]["pending"], 2)

    def test_proxy_summary_includes_429_retry_and_key_cooldown_metrics(self) -> None:
        summary = preview.summarize_proxy_health(_health())
        self.assertTrue(summary["running"])
        self.assertEqual(
            (
                summary["total_requests"],
                summary["total_success"],
                summary["total_429"],
                summary["total_retries"],
                summary["total_retry_sleep_sec"],
                summary["cooling_keys"],
            ),
            (20, 17, 3, 4, 7.5, 1),
        )
        self.assertEqual(summary["key_cooldowns"][0]["key"], "tok…2222")
        provider = summary["providers"]["tokenrouter"]
        self.assertEqual(provider["cooling_keys"], 1)
        self.assertEqual(provider["model_cooldowns"], {"demo-model": 12.5})
        text = "\n".join(preview.format_proxy_summary(summary))
        for needle in (
            "requests=20 success=17 429=3 retries=4 retry_sleep=7.5s",
            "key cooldowns: tokenrouter:tok…2222=12.3s",
            "cooling=1",
            "model_cooldowns=[demo-model=12.5s]",
        ):
            self.assertIn(needle, text)
        stopped = preview.summarize_proxy_health(None)
        self.assertFalse(stopped["running"])
        self.assertIn(
            "(proxy not running)", "\n".join(preview.format_proxy_summary(stopped))
        )

    def test_config_and_worktree_warnings_for_enabled_projects_only(self) -> None:
        dirty_repo = self.tmp / "dirty-repo"
        dirty_repo.mkdir()
        clean_repo = self.tmp / "clean-repo"
        clean_repo.mkdir()
        projects = [
            {"name": "dirty", "path": str(dirty_repo), "branch": "staging", "enabled": True,
             "notes": "Disabled: had dirty files at setup time."},
            {"name": "clean", "path": str(clean_repo), "branch": "staging", "enabled": True,
             "notes": "Clean staging branch."},
            {"name": "missing", "path": str(self.tmp / "nope"), "branch": "staging",
             "enabled": True, "notes": "Clean."},
            {"name": "disabled", "path": str(dirty_repo), "branch": "staging",
             "enabled": False, "notes": "Disabled: intentional."},
        ]
        cfg = {"queues_dir": str(self.queues_dir), "projects": projects}
        with (
            mock.patch.object(
                runner,
                "git_branch",
                side_effect=lambda repo: "main"
                if repo.name == "dirty-repo"
                else "staging",
            ),
            mock.patch.object(
                runner,
                "git_is_dirty",
                side_effect=lambda repo: repo.name == "dirty-repo",
            ),
        ):
            report = preview.collect_status_report(
                cfg,
                {"projects": {}, "daily_usage": {}},
                processes=preview.summarize_processes(),
                proxy_health=None,
                check_guard=False,
            )
        by_name = {item["name"]: item for item in report["projects"]}
        dirty = by_name["dirty"]["warnings"]
        self.assertTrue(any("notes say Disabled" in w for w in dirty))
        self.assertTrue(
            any("wrong branch 'main' (expected 'staging')" in w for w in dirty)
        )
        self.assertTrue(any("worktree is dirty" in w for w in dirty))
        self.assertEqual(by_name["clean"]["warnings"], [])
        self.assertTrue(
            any("repo path missing" in w for w in by_name["missing"]["warnings"])
        )
        self.assertEqual(by_name["disabled"]["warnings"], [])
        self.assertEqual(by_name["disabled"]["worker"]["status"], "disabled")
        self.assertTrue(
            any(w.startswith("dirty: notes say Disabled") for w in report["warnings"])
        )

    def test_status_report_and_brief_output(self) -> None:
        with (
            mock.patch.object(runner, "git_branch", return_value="staging"),
            mock.patch.object(runner, "git_is_dirty", return_value=False),
            mock.patch.object(
                runner,
                "check_preflight_guards",
                return_value=(False, "low_disk:5.0%<15.0%"),
            ),
        ):
            report = preview.collect_status_report(
                self.cfg,
                self.state,
                processes=preview.summarize_processes("111", "", "333"),
                proxy_health=_health(),
                logs_dir=self.logs_dir,
                recent_log_lines=3,
            )
        payload = json.loads(json.dumps(report))
        self.assertTrue(payload["processes"]["watchdog"]["running"])
        self.assertEqual(payload["processes"]["proxy"]["pids"], [])
        self.assertTrue(payload["guard"]["active"])
        self.assertEqual(payload["guard"]["reason"], "low_disk:5.0%<15.0%")
        self.assertEqual(payload["proxy"]["summary"]["total_429"], 3)
        self.assertEqual(payload["warnings"], [])
        self.assertEqual(payload["recent_runner_log"], ["line 18", "line 19", "line 20"])
        self.assertEqual(
            payload["projects"][0]["worker"],
            {"status": "busy", "active_task": "p1", "round": 2},
        )
        brief = preview.format_status_report(report)
        for needle in (
            "=== PROXY HEALTH ===",
            "requests=20 success=17 429=3 retries=4",
            "key cooldowns: tokenrouter:tok…2222=12.3s",
            "watchdog: RUNNING (PID 111)",
            "proxy: STOPPED",
            "runner: RUNNING (PID 333)",
            "guard: ACTIVE (low_disk:5.0%<15.0%)",
            "workers: demo=busy(p1 r2)",
            "pending=2 in_progress=1 blocked=1 done=1 total=5",
            "worker=busy(p1 r2)",
            "conflicts: 2 queue/state conflict(s)",
            "pending-in-queue-but-state-blocked: blocked-task: Pending but blocked",
            "orphaned-in-progress: running: Running task",
            "status: DRIFT in 1 project(s) (2 finding(s))",
            "=== REPO HYGIENE ===",
            "line 20",
        ):
            self.assertIn(needle, brief)


class TestStatusCLI(StatusFixture):
    def _run_preview(self, argv: list[str]) -> tuple[int, str, str]:
        stdout, stderr = io.StringIO(), io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["preview.py", *argv]),
            mock.patch.object(
                runner,
                "check_proxy_health",
                return_value={
                    "ok": True,
                    "total_requests": 3,
                    "total_success": 3,
                    "total_retries": 0,
                    "providers": {},
                },
            ),
            mock.patch.object(runner, "git_branch", return_value="staging"),
            mock.patch.object(runner, "git_is_dirty", return_value=False),
            mock.patch.object(
                runner, "check_preflight_guards", return_value=(True, "")
            ),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = preview.main()
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_status_json_and_brief_output(self) -> None:
        base = [
            "--status",
            "--config",
            str(self._config_path()),
            "--state",
            str(self.state_path),
            "--logs-dir",
            str(self.logs_dir),
        ]
        rc, out, err = self._run_preview(
            [*base, "--json", "--watchdog-pids", "444", "--runner-pids", "555, 666"]
        )
        self.assertEqual(rc, 0, err)
        payload = json.loads(out)
        self.assertTrue(payload["processes"]["watchdog"]["running"])
        self.assertEqual(payload["processes"]["watchdog"]["pids"], ["444"])
        self.assertEqual(payload["processes"]["runner"]["pids"], ["555", "666"])
        self.assertEqual(payload["proxy"]["summary"]["total_requests"], 3)
        self.assertFalse(payload["guard"]["active"])
        project = payload["projects"][0]
        self.assertEqual(project["queue"]["counts"]["pending"], 2)
        self.assertIn(
            "pending-in-queue-but-state-blocked: blocked-task: Pending but blocked",
            project["conflicts"],
        )
        self.assertTrue(payload["reconcile"]["had_drift"])
        self.assertEqual(len(payload["recent_runner_log"]), 15)

        rc, out, err = self._run_preview([*base, "--brief"])
        self.assertEqual(rc, 0, err)
        self.assertIn("=== PROXY HEALTH ===", out)
        self.assertIn("requests=3 success=3", out)
        self.assertIn("=== PROCESSES ===", out)
        self.assertIn("=== PROJECTS ===", out)
        self.assertIn("pending=2 in_progress=1 blocked=1 done=1 total=5", out)
        self.assertIn(
            "pending-in-queue-but-state-blocked: blocked-task: Pending but blocked",
            out,
        )
        self.assertIn("=== QUEUE/STATE RECONCILE ===", out)
        self.assertIn("=== RECENT RUNNER LOG ===", out)


class TestStatusScript(unittest.TestCase):
    def test_help_and_unknown_option(self) -> None:
        script = ROOT / "status.sh"
        help_result = subprocess.run(
            ["bash", str(script), "--help"], capture_output=True, text=True
        )
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        for flag in ("--brief", "--json", "key cooldown"):
            self.assertIn(flag, help_result.stdout)
        bad = subprocess.run(
            ["bash", str(script), "--bogus"], capture_output=True, text=True
        )
        self.assertEqual(bad.returncode, 2)
        self.assertIn("Unknown option", bad.stderr)

    def test_status_sh_json_integration(self) -> None:
        with tempfile.TemporaryDirectory() as tmp_name:
            tmp = pathlib.Path(tmp_name)
            for name in ("status.sh", "preview.py", "runner.py"):
                shutil.copy2(ROOT / name, tmp / name)
            repo = tmp / "repo"
            repo.mkdir()
            _git(repo, "init", "-b", "staging")
            _git(repo, "config", "user.email", "test@example.com")
            _git(repo, "config", "user.name", "Test")
            (repo / "a.txt").write_text("a\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")
            for sub in ("queues", "state", "logs"):
                (tmp / sub).mkdir()
            (tmp / "queues" / "demo.json").write_text(
                json.dumps([
                    {"task_id": "pending-task", "title": "Pending", "status": "pending"},
                    {"task_id": "blocked-task", "title": "Blocked", "status": "blocked"},
                ]), encoding="utf-8",
            )
            (tmp / "state" / "state.json").write_text(
                json.dumps({
                    "projects": {"demo": {
                        "last_status": "idle",
                        "completed": [],
                        "blocked": [{"task_id": "pending-task"}, {"task_id": "blocked-task"}],
                    }},
                    "daily_usage": {},
                }), encoding="utf-8",
            )
            (tmp / "projects.json").write_text(
                json.dumps({
                    "queues_dir": str(tmp / "queues"),
                    "projects": [{
                        "name": "demo", "path": str(repo), "branch": "staging",
                        "enabled": True, "notes": "Disabled: stale note.",
                    }],
                }), encoding="utf-8",
            )
            (tmp / "logs" / "runner.log").write_text("hello log\n", encoding="utf-8")
            venv_bin = tmp / ".venv" / "bin"
            venv_bin.mkdir(parents=True)
            python = venv_bin / "python"
            python.write_text(
                f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n", encoding="utf-8"
            )
            python.chmod(0o755)
            env = os.environ.copy()
            env["PROXY_PORT"] = "1"
            result = subprocess.run(
                ["bash", str(tmp / "status.sh"), "--json"],
                cwd=tmp,
                env=env,
                capture_output=True,
                text=True,
                timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            payload = json.loads(result.stdout)
            project = payload["projects"][0]
            self.assertEqual(project["name"], "demo")
            self.assertEqual(project["queue"]["counts"]["pending"], 1)
            self.assertEqual(project["queue"]["counts"]["blocked"], 1)
            self.assertIn(
                "pending-in-queue-but-state-blocked: pending-task: Pending",
                project["conflicts"],
            )
            self.assertTrue(
                any("notes say Disabled" in warning for warning in project["warnings"])
            )
            self.assertIn("hello log", payload["recent_runner_log"])


if __name__ == "__main__":
    unittest.main()
