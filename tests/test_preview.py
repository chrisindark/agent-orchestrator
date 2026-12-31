from __future__ import annotations

import contextlib
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import preview  # noqa: E402
import runner  # noqa: E402


class TestPreviewHelpers(unittest.TestCase):
    def test_fmt_task_variants(self) -> None:
        next_task = {
            "task_id": "first",
            "title": "First task",
            "status": "pending",
            "branch": "feature",
        }
        self.assertEqual(
            preview.fmt_task(next_task, 0),
            "    → NEXT [pending] [branch:feature] first: First task",
        )
        queued_task = {"task_id": "second", "title": "Second task", "status": "pending"}
        self.assertEqual(
            preview.fmt_task(queued_task, 1),
            "      #2  [pending] second: Second task",
        )
        done_task = {"task_id": "third", "status": "done"}
        self.assertEqual(
            preview.fmt_task(done_task, 0),
            "      #1  [done] third: third",
        )
        gated_task = {
            "task_id": "gated",
            "title": "Gated task",
            "status": "pending",
            "depends_on": ["first", "second"],
        }
        self.assertEqual(
            preview.fmt_task(gated_task, 1),
            "      #2  [pending] gated: Gated task (waiting on: first, second)",
        )
        self.assertEqual(
            preview.fmt_task(gated_task, 1, {"first"}),
            "      #2  [pending] gated: Gated task (waiting on: second)",
        )
        self.assertEqual(
            preview.fmt_task(gated_task, 1, {"first", "second"}),
            "      #2  [pending] gated: Gated task",
        )


class TestPreviewCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        self.repo = self.tmp / "demo-repo"
        self.repo.mkdir()
        self.queues_dir = self.tmp / "queues"
        self.queues_dir.mkdir()
        self.queue_path = self.queues_dir / "demo.json"
        self.state_path = self.tmp / "state.json"
        self.state_path.write_text(
            json.dumps(
                {
                    "idle_notified": False,
                    "projects": {
                        "demo": {
                            "last_status": "idle",
                            "completed": [{"task_id": "done-task"}],
                            "blocked": [{"task_id": "blocked-task"}],
                        }
                    },
                }
            ),
            encoding="utf-8",
        )
        self.cfg_path = self.tmp / "projects.json"
        self._write_config()

    def _write_config(self, projects: list[dict[str, object]] | None = None) -> None:
        if projects is None:
            projects = [
                {
                    "name": "demo",
                    "path": str(self.repo),
                    "branch": "staging",
                    "enabled": True,
                },
                {
                    "name": "disabled",
                    "path": str(self.repo),
                    "branch": "staging",
                    "enabled": False,
                },
            ]
        self.cfg_path.write_text(
            json.dumps(
                {
                    "primary_model": "tokenrouter-local/demo-free",
                    "queues_dir": str(self.queues_dir),
                    "projects": projects,
                }
            ),
            encoding="utf-8",
        )

    def _run_main(
        self,
        argv: list[str],
        *,
        branch: str = "staging",
        dirty: bool = False,
        head: str = "abcdef1234567890",
        proxy_ok: bool = True,
        queue_only: bool = True,
        idle_skip: tuple[bool, str] = (False, ""),
        ask_orchestrator: mock.Mock | None = None,
    ) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        ask = ask_orchestrator or mock.Mock(return_value=(True, {"action": "NONE", "reason": "none"}))
        with (
            mock.patch.object(sys, "argv", ["preview.py", *argv]),
            mock.patch.object(runner, "STATE_PATH", self.state_path),
            mock.patch.object(runner, "git_branch", return_value=branch),
            mock.patch.object(runner, "git_is_dirty", return_value=dirty),
            mock.patch.object(runner, "git_head", return_value=head),
            mock.patch.object(runner, "check_proxy_health", return_value={"ok": True} if proxy_ok else None),
            mock.patch.object(runner, "is_queue_only", return_value=queue_only),
            mock.patch.object(runner, "should_skip_idle_orchestrator", return_value=idle_skip),
            mock.patch.object(runner, "ask_orchestrator", ask),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = preview.main()
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_project_not_found_returns_2(self) -> None:
        rc, out, err = self._run_main(
            ["--config", str(self.cfg_path), "--project", "missing"]
        )
        self.assertEqual(rc, 2)
        self.assertEqual(out, "")
        self.assertIn("Project 'missing' not found", err)

    def test_pending_queue_filters_known_tasks_and_shows_fifo_and_other_items(self) -> None:
        self.queue_path.write_text(
            json.dumps(
                [
                    {"task_id": "done-task", "title": "Already done"},
                    {"task_id": "blocked-task", "title": "Already blocked"},
                    {"task_id": "first", "title": "First task", "status": "pending"},
                    {
                        "task_id": "feature",
                        "title": "Feature task",
                        "status": "pending",
                        "branch": "feature",
                    },
                    {"task_id": "running", "title": "Running task", "status": "in_progress"},
                ]
            ),
            encoding="utf-8",
        )
        rc, out, err = self._run_main(["--config", str(self.cfg_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("=== demo (enabled) ===", out)
        self.assertIn("pending / 5 total", out)
        self.assertIn("(2 pending / 5 total)", out)
        self.assertIn("completed=1 | blocked=1", out)
        self.assertIn("HEAD=abcdef12", out)
        self.assertIn("→ NEXT [pending] first: First task", out)
        self.assertIn("[branch:feature] feature: Feature task", out)
        self.assertIn("POP FIFO task 'first'", out)
        self.assertIn("non-pending queue entries:", out)
        self.assertIn("[in_progress] running: Running task", out)
        self.assertNotIn("=== disabled", out)

    def test_pending_queue_shows_waiting_on_for_unmet_dependencies(self) -> None:
        self.queue_path.write_text(
            json.dumps(
                [
                    {"task_id": "done-task", "title": "Already done"},
                    {
                        "task_id": "ready-task",
                        "title": "Ready task",
                        "status": "pending",
                        "depends_on": ["done-task"],
                    },
                    {
                        "task_id": "gated-task",
                        "title": "Gated task",
                        "status": "pending",
                        "depends_on": ["done-task", "later-task"],
                    },
                ]
            ),
            encoding="utf-8",
        )
        rc, out, err = self._run_main(["--config", str(self.cfg_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("ready-task: Ready task", out)
        self.assertNotIn("ready-task: Ready task (waiting on:", out)
        self.assertIn("gated-task: Gated task (waiting on: later-task)", out)

    def test_gated_first_task_does_not_take_next_marker_or_pop_slot(self) -> None:
        self.queue_path.write_text(
            json.dumps(
                [
                    {
                        "task_id": "gated-task",
                        "title": "Gated task",
                        "status": "pending",
                        "depends_on": ["later-task"],
                    },
                    {"task_id": "ready-task", "title": "Ready task", "status": "pending"},
                ]
            ),
            encoding="utf-8",
        )
        rc, out, err = self._run_main(["--config", str(self.cfg_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertIn("#1  [pending] gated-task: Gated task (waiting on: later-task)", out)
        self.assertNotIn("→ NEXT [pending] gated-task", out)
        self.assertIn("→ NEXT [pending] ready-task: Ready task", out)
        self.assertIn("POP FIFO task 'ready-task'", out)
        self.assertNotIn("POP FIFO task 'gated-task'", out)

        # All pending tasks gated: no NEXT marker and explicit WAITING next line.
        self.queue_path.write_text(
            json.dumps(
                [
                    {
                        "task_id": "gated-task",
                        "title": "Gated task",
                        "status": "pending",
                        "depends_on": ["later-task"],
                    },
                ]
            ),
            encoding="utf-8",
        )
        rc, out, err = self._run_main(["--config", str(self.cfg_path)])
        self.assertEqual(rc, 0)
        self.assertEqual(err, "")
        self.assertNotIn("→ NEXT", out)
        self.assertIn("WAITING (all pending tasks are waiting on dependencies)", out)

    def test_disabled_pending_queue_reports_disabled_next(self) -> None:
        (self.queues_dir / "disabled.json").write_text(
            json.dumps([{"task_id": "first", "title": "First task"}]),
            encoding="utf-8",
        )
        rc, out, _ = self._run_main(["--config", str(self.cfg_path), "--project", "disabled"])
        self.assertEqual(rc, 0)
        self.assertIn("=== disabled (disabled) ===", out)
        self.assertIn("DISABLED (would pop 'first' when enabled)", out)

    def test_missing_repo_and_wrong_branch_and_dirty_skip(self) -> None:
        self._write_config(
            [
                {
                    "name": "missing",
                    "path": str(self.tmp / "nope"),
                    "branch": "staging",
                    "enabled": True,
                }
            ]
        )
        rc, out, _ = self._run_main(["--config", str(self.cfg_path)])
        self.assertEqual(rc, 0)
        self.assertIn("SKIP (path missing)", out)

        self._write_config()
        self.queue_path.write_text(
            json.dumps([{"task_id": "first", "title": "First task"}]),
            encoding="utf-8",
        )
        rc, out, _ = self._run_main(["--config", str(self.cfg_path)], branch="main")
        self.assertEqual(rc, 0)
        self.assertIn("SKIP (wrong branch 'main')", out)

        rc, out, _ = self._run_main(["--config", str(self.cfg_path)], dirty=True)
        self.assertEqual(rc, 0)
        self.assertIn("SKIP (dirty worktree", out)

    def test_empty_queue_preview_modes(self) -> None:
        self.queue_path.write_text("[]\n", encoding="utf-8")
        rc, out, _ = self._run_main(["--config", str(self.cfg_path)], queue_only=True)
        self.assertEqual(rc, 0)
        self.assertIn("IDLE (queue-only mode; run discover.py --project demo", out)

        rc, out, _ = self._run_main(
            ["--config", str(self.cfg_path)],
            queue_only=False,
            idle_skip=(True, "HEAD 12345678 & roadmap unchanged"),
        )
        self.assertEqual(rc, 0)
        self.assertIn(
            "IDLE (skipping ao-orchestrator: HEAD 12345678 & roadmap unchanged)", out
        )

        rc, out, _ = self._run_main(["--config", str(self.cfg_path)], queue_only=False)
        self.assertEqual(rc, 0)
        self.assertIn("Queue empty → fallback to ao-orchestrator on roadmap", out)

    def test_empty_queue_disabled_and_wrong_branch_and_dirty(self) -> None:
        self.queue_path.write_text("[]\n", encoding="utf-8")
        rc, out, _ = self._run_main(["--config", str(self.cfg_path), "--project", "disabled"])
        self.assertEqual(rc, 0)
        self.assertIn("  next:      DISABLED", out)

        rc, out, _ = self._run_main(["--config", str(self.cfg_path)], queue_only=False, branch="main")
        self.assertEqual(rc, 0)
        self.assertIn("SKIP (wrong branch 'main')", out)

        rc, out, _ = self._run_main(["--config", str(self.cfg_path)], queue_only=False, dirty=True)
        self.assertEqual(rc, 0)
        self.assertIn("SKIP (dirty worktree", out)

    def test_discover_requires_proxy_health(self) -> None:
        self.queue_path.write_text("[]\n", encoding="utf-8")
        rc, out, err = self._run_main(
            ["--config", str(self.cfg_path), "--discover"], proxy_ok=False
        )
        self.assertEqual(rc, 1)
        self.assertEqual(out, "")
        self.assertIn("ERROR: --discover needs the proxy running", err)

    def test_discover_outcomes_render_all_orchestrator_results(self) -> None:
        self.queue_path.write_text("[]\n", encoding="utf-8")
        plans: list[tuple[bool, dict[str, object] | None]] = [
            (False, None),
            (True, None),
            (True, {"action": "NONE", "reason": "roadmap complete"}),
            (
                True,
                {
                    "action": "TASK",
                    "task_id": "add-tests",
                    "title": "Add tests",
                    "rationale": "raise coverage",
                },
            ),
            (True, {"action": "TASK", "task_id": "clean-up", "title": "Clean up"}),
        ]
        ask = mock.Mock(side_effect=plans)
        outputs = []
        for _ in plans:
            rc, out, _ = self._run_main(
                ["--config", str(self.cfg_path), "--discover"],
                queue_only=False,
                ask_orchestrator=ask,
            )
            self.assertEqual(rc, 0)
            outputs.append(out)

        self.assertEqual(ask.call_count, 5)
        self.assertIn("(ao-orchestrator invocation failed)", outputs[0])
        self.assertIn("(no valid JSON returned)", outputs[1])
        self.assertIn("NONE (roadmap complete)", outputs[2])
        self.assertIn("→ SUGGESTED: add-tests: Add tests", outputs[3])
        self.assertIn("rationale: raise coverage", outputs[3])
        self.assertIn("→ SUGGESTED: clean-up: Clean up", outputs[4])
        self.assertNotIn("rationale:", outputs[4])


if __name__ == "__main__":
    unittest.main()
