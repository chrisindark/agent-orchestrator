from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile
import unittest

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
        raw_nl = 'Pre\n{"action":"TASK","task_id":"nl","instructions":"line 1\nline 2"}\nPost'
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

    def test_stash_find_and_restore(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = pathlib.Path(tmp) / "repo"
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


if __name__ == "__main__":
    unittest.main()
