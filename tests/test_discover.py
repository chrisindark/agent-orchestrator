from __future__ import annotations

import contextlib
import copy
import io
import json
import pathlib
import sys
import tempfile
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import discover  # noqa: E402
import runner  # noqa: E402


class TestDiscoverHelpers(unittest.TestCase):
    def test_build_dedup_state_merges_ids_without_mutating_pstate(self) -> None:
        pstate = {
            "completed": [{"task_id": "done", "title": "Done"}],
            "blocked": [{"task_id": "blocked"}],
            "last_status": "idle",
        }
        snapshot = copy.deepcopy(pstate)

        merged = discover.build_dedup_state(
            pstate,
            existing_queue_ids={"done", "queued"},
            seen_this_run={"seen", "queued"},
        )

        self.assertEqual(pstate, snapshot)
        self.assertEqual(
            merged["completed"],
            [
                {"task_id": "done", "title": "Done"},
                {"task_id": "queued"},
                {"task_id": "seen"},
            ],
        )
        self.assertEqual(merged["blocked"], [{"task_id": "blocked"}])

        # Mutating returned lists must not leak back into the input pstate.
        merged["completed"].append({"task_id": "extra"})
        merged["blocked"].clear()
        self.assertEqual(pstate, snapshot)

    def test_format_queue_entry_metadata_and_default_test_cmd(self) -> None:
        proj = {"name": "demo", "branch": "staging", "test_cmd": "python3 -m unittest"}
        plan = {
            "task_id": "add-thing",
            "title": "Add thing",
            "instructions": "Do the thing",
            "rationale": "  because reasons  ",
        }
        with mock.patch.object(runner, "now_iso", return_value="2026-01-02T03:04:05+00:00"):
            entry = discover.format_queue_entry(plan, proj)

        self.assertEqual(entry["task_id"], "add-thing")
        self.assertEqual(entry["status"], "pending")
        self.assertEqual(entry["source"], "discovery")
        self.assertEqual(entry["discovered_at"], "2026-01-02T03:04:05+00:00")
        self.assertEqual(entry["rationale"], "because reasons")
        self.assertEqual(entry["test_cmd"], "python3 -m unittest")


class TestDiscoverCLI(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.tmp = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)

        self.repo = self.tmp / "demo-repo"
        self.repo.mkdir()
        (self.repo / "README.md").write_text("hello\n", encoding="utf-8")

        self.queues_dir = self.tmp / "queues"
        self.queues_dir.mkdir()
        self.queue_path = self.queues_dir / "demo.json"
        self.state_path = self.tmp / "state.json"

        self.cfg_path = self.tmp / "projects.json"
        self.cfg_path.write_text(
            json.dumps(
                {
                    "proxy_url": "http://127.0.0.1:1",
                    "queues_dir": str(self.queues_dir),
                    "projects": [
                        {
                            "name": "demo",
                            "path": str(self.repo),
                            "branch": "staging",
                            "enabled": True,
                            "test_cmd": "python3 -m unittest discover -s tests -v",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )

    def _run_main(self, argv: list[str], ask_orchestrator: mock.Mock) -> tuple[int, str, str]:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with (
            mock.patch.object(sys, "argv", ["discover.py", *argv]),
            mock.patch.object(runner, "check_proxy_health", return_value={"ok": True}),
            mock.patch.object(runner, "git_branch", return_value="staging"),
            mock.patch.object(runner, "git_is_dirty", return_value=False),
            mock.patch.object(runner, "ask_orchestrator", ask_orchestrator),
            mock.patch.object(runner, "STATE_PATH", self.state_path),
            mock.patch.object(runner, "LOGS_DIR", self.tmp / "logs"),
            contextlib.redirect_stdout(stdout),
            contextlib.redirect_stderr(stderr),
        ):
            rc = discover.main()
        return rc, stdout.getvalue(), stderr.getvalue()

    def test_duplicate_known_queue_task_id_stops_discovery(self) -> None:
        self.queue_path.write_text(
            json.dumps([{"task_id": "already-there", "title": "Existing", "status": "pending"}]),
            encoding="utf-8",
        )
        plan = {
            "task_id": "already-there",
            "title": "Duplicate existing",
            "instructions": "Should be skipped",
        }
        ask = mock.Mock(return_value=(True, plan))

        rc, out, _ = self._run_main(
            ["--config", str(self.cfg_path), "--project", "demo", "--count", "3", "--json"],
            ask,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(ask.call_count, 1)
        results = json.loads(out)
        self.assertEqual(results["demo"]["status"], "duplicate:already-there")
        self.assertEqual(results["demo"]["discovered"], [])
        self.assertEqual(results["demo"]["enqueued"], 0)

    def test_repeated_task_id_stops_after_second_attempt(self) -> None:
        plan = {
            "task_id": "new-task",
            "title": "New task",
            "instructions": "Do new task",
        }
        ask = mock.Mock(return_value=(True, plan))

        rc, out, _ = self._run_main(
            ["--config", str(self.cfg_path), "--project", "demo", "--count", "3", "--json"],
            ask,
        )

        self.assertEqual(rc, 0)
        self.assertEqual(ask.call_count, 2)
        results = json.loads(out)
        self.assertEqual(results["demo"]["status"], "duplicate:new-task")
        self.assertEqual(len(results["demo"]["discovered"]), 1)
        # The second query's dedup state must include the task seen this run.
        second_dedup_state = ask.call_args_list[1].args[4]
        self.assertIn({"task_id": "new-task"}, second_dedup_state["completed"])

    def test_enqueue_writes_temp_queue_without_touching_repo(self) -> None:
        existing = [{"task_id": "existing-task", "title": "Existing", "status": "pending"}]
        self.queue_path.write_text(json.dumps(existing), encoding="utf-8")

        def snapshot_repo() -> dict[str, bytes | None]:
            return {
                str(path.relative_to(self.repo)): (path.read_bytes() if path.is_file() else None)
                for path in self.repo.rglob("*")
            }

        before = snapshot_repo()
        plan = {
            "task_id": "discovered-task",
            "title": "Discovered task",
            "instructions": "Implement coverage",
            "rationale": "missing tests",
        }
        ask = mock.Mock(return_value=(True, plan))

        rc, _, _ = self._run_main(
            ["--config", str(self.cfg_path), "--project", "demo", "--enqueue"],
            ask,
        )

        self.assertEqual(rc, 0)
        queued = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertEqual(len(queued), 2)
        self.assertEqual(queued[0], existing[0])
        new_entry = queued[1]
        self.assertEqual(new_entry["task_id"], "discovered-task")
        self.assertEqual(new_entry["status"], "pending")
        self.assertEqual(new_entry["source"], "discovery")
        self.assertEqual(new_entry["rationale"], "missing tests")
        self.assertEqual(
            new_entry["test_cmd"], "python3 -m unittest discover -s tests -v"
        )
        self.assertTrue(new_entry.get("discovered_at"))
        self.assertEqual(snapshot_repo(), before)

    def test_enqueue_rereads_under_lock_preserving_concurrent_updates_and_wrapper(self) -> None:
        wrapper = {
            "schema": 3,
            "meta": {"keep": True},
            "tasks": [
                {
                    "task_id": "existing-task",
                    "title": "Existing",
                    "status": "pending",
                    "custom": "v1",
                },
                {"task_id": "other-task", "title": "Other", "status": "pending"},
            ],
        }
        self.queue_path.write_text(json.dumps(wrapper), encoding="utf-8")
        plan = {
            "task_id": "discovered-task",
            "title": "Discovered task",
            "instructions": "Implement coverage",
        }

        def ask_side_effect(*_args: object, **_kwargs: object):
            # Simulate a runner/cleanup update landing after discover's initial read.
            with runner.queue_lock(self.queue_path):
                items, wrapper_doc = runner.load_queue_document(self.queue_path)
                items[0]["status"] = "in_progress"
                items[0]["custom"] = "v2"
                items[0]["runner_added"] = {"a": 1}
                items.append(
                    {"task_id": "runner-inserted", "title": "Inserted", "status": "pending"}
                )
                runner.save_queue(self.queue_path, items, wrapper_doc)
            return True, plan

        ask = mock.Mock(side_effect=ask_side_effect)
        rc, out, _ = self._run_main(
            ["--config", str(self.cfg_path), "--project", "demo", "--enqueue", "--json"],
            ask,
        )

        self.assertEqual(rc, 0)
        results = json.loads(out)
        self.assertEqual(results["demo"]["enqueued"], 1)
        doc = json.loads(self.queue_path.read_text(encoding="utf-8"))
        self.assertIsInstance(doc, dict)
        self.assertEqual(doc["schema"], 3)
        self.assertEqual(doc["meta"], {"keep": True})
        self.assertEqual(
            [item["task_id"] for item in doc["tasks"]],
            ["existing-task", "other-task", "runner-inserted", "discovered-task"],
        )
        existing = doc["tasks"][0]
        self.assertEqual(existing["status"], "in_progress")
        self.assertEqual(existing["custom"], "v2")
        self.assertEqual(existing["runner_added"], {"a": 1})
        discovered = doc["tasks"][-1]
        self.assertEqual(discovered["status"], "pending")
        self.assertEqual(discovered["source"], "discovery")

    def test_dry_run_previews_without_enqueueing(self) -> None:
        plan = {
            "task_id": "dry-task",
            "title": "Dry run task",
            "instructions": "Preview only",
        }
        ask = mock.Mock(return_value=(True, plan))

        rc, out, _ = self._run_main(
            ["--config", str(self.cfg_path), "--project", "demo", "--dry-run"],
            ask,
        )

        self.assertEqual(rc, 0)
        self.assertFalse(self.queue_path.exists())
        self.assertIn("(dry-run only — nothing enqueued", out)

    def test_enqueue_and_dry_run_conflict_rejected_before_llm(self) -> None:
        ask = mock.Mock(return_value=(True, {}))

        rc, _, err = self._run_main(
            ["--config", str(self.cfg_path), "--project", "demo", "--enqueue", "--dry-run"],
            ask,
        )

        self.assertEqual(rc, 2)
        self.assertEqual(ask.call_count, 0)
        self.assertIn("--enqueue and --dry-run", err)

    def test_json_mode_stdout_remains_parseable_when_orchestrator_prints(self) -> None:
        def noisy_ask(*_args: object, **_kwargs: object) -> tuple[bool, dict[str, str]]:
            print("runner log noise from ask_orchestrator")
            return True, {
                "task_id": "json-task",
                "title": "JSON task",
                "instructions": "Do it",
                "rationale": "why",
            }

        ask = mock.Mock(side_effect=noisy_ask)

        rc, out, err = self._run_main(
            ["--config", str(self.cfg_path), "--project", "demo", "--json"],
            ask,
        )

        self.assertEqual(rc, 0)
        results = json.loads(out)
        self.assertEqual(results["demo"]["status"], "ok")
        self.assertEqual(len(results["demo"]["discovered"]), 1)
        self.assertEqual(results["demo"]["discovered"][0]["task_id"], "json-task")
        self.assertIn("runner log noise from ask_orchestrator", err)
        self.assertNotIn("runner log noise from ask_orchestrator", out)


if __name__ == "__main__":
    unittest.main()
