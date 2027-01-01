from __future__ import annotations

import datetime as dt
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
CLEANUP_SCRIPT = ROOT / "cleanup.sh"


def _iso_days_ago(days: int) -> str:
    return (dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=days)).isoformat(
        timespec="seconds"
    )


def _old_ts(days: int = 30) -> float:
    return time.time() - (days * 86400)


def _set_mtime(path: pathlib.Path, ts: float) -> None:
    os.utime(path, (ts, ts))


def _write_json(path: pathlib.Path, data: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


class CleanupScriptTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        shutil.copy2(CLEANUP_SCRIPT, self.root / "cleanup.sh")
        (self.root / "logs").mkdir()
        (self.root / "queues").mkdir()
        (self.root / "state").mkdir()
        # PATH shim so tests never depend on a real opencode process being absent.
        self.bin_dir = self.root / "_bin"
        self.bin_dir.mkdir()
        pgrep = self.bin_dir / "pgrep"
        pgrep.write_text(
            "#!/bin/sh\n"
            'if [ -n "${FAKE_PGREP_RC:-}" ]; then\n'
            '  exit "$FAKE_PGREP_RC"\n'
            "fi\n"
            'if [ -n "${FAKE_PGREP_PIDS:-}" ]; then\n'
            '  printf "%s\\n" "$FAKE_PGREP_PIDS"\n'
            "  exit 0\n"
            "fi\n"
            "exit 1\n",
            encoding="utf-8",
        )
        pgrep.chmod(0o755)
        self.opencode_dir = self.root / "opencode-data"
        self.opencode_dir.mkdir()

    def _run(
        self,
        *args: str,
        fake_pids: str = "",
        fake_pgrep_rc: str = "",
    ) -> subprocess.CompletedProcess[str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        if fake_pids:
            env["FAKE_PGREP_PIDS"] = fake_pids
        if fake_pgrep_rc:
            env["FAKE_PGREP_RC"] = fake_pgrep_rc
        return subprocess.run(
            [str(self.root / "cleanup.sh"), *args],
            cwd=self.root,
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )


class TestCleanupDryRun(CleanupScriptTestBase):
    def test_dry_run_modifies_nothing(self) -> None:
        old = _old_ts(30)
        recent = time.time()

        old_log = self.root / "logs" / "proj-coder-task-r1.log"
        old_patch = self.root / "logs" / "proj-blocked-task.patch"
        core_log = self.root / "logs" / "runner.log"
        recent_log = self.root / "logs" / "proj-coder-recent-r1.log"
        for path in (old_log, old_patch, core_log, recent_log):
            path.write_text("x\n", encoding="utf-8")
        _set_mtime(old_log, old)
        _set_mtime(old_patch, old)
        _set_mtime(core_log, old)
        _set_mtime(recent_log, recent)

        queue_path = self.root / "queues" / "demo.json"
        queue_data = [
            {
                "task_id": "old-done",
                "title": "old done",
                "status": "done",
                "updated_at": _iso_days_ago(30),
            }
        ]
        _write_json(queue_path, queue_data)
        state_path = self.root / "state" / "state.json"
        state_bytes = json.dumps(
            {"projects": {"demo": {"completed": [{"task_id": "old-done"}]}}}
        ).encode("utf-8")
        state_path.write_bytes(state_bytes)

        oc_log = self.opencode_dir / "log" / "old.log"
        oc_log.parent.mkdir(parents=True, exist_ok=True)
        oc_log.write_text("log\n", encoding="utf-8")
        _set_mtime(oc_log, old)

        before_logs = sorted(p.name for p in (self.root / "logs").iterdir())

        result = self._run("--opencode-dir", str(self.opencode_dir), "--days", "14")
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout

        self.assertIn("DRY-RUN", out)
        self.assertIn("Would delete 2 expired", out)
        self.assertIn(old_log.name, out)
        self.assertIn(old_patch.name, out)
        self.assertNotIn(f"- {core_log.name}", out)
        self.assertNotIn(recent_log.name, out)
        self.assertEqual(sorted(p.name for p in (self.root / "logs").iterdir()), before_logs)

        self.assertIn("Would archive 1 done item(s)", out)
        self.assertEqual(json.loads(queue_path.read_text(encoding="utf-8")), queue_data)
        self.assertFalse((self.root / "queues" / "archive").exists())

        self.assertIn("Would remove 1 entry(ies)", out)
        self.assertTrue(oc_log.exists())

        self.assertEqual(state_path.read_bytes(), state_bytes)
        self.assertIn("Dry-run complete: nothing was deleted or modified", out)


class TestCleanupLogsApply(CleanupScriptTestBase):
    def test_apply_logs_runs_runner_prune_logs(self) -> None:
        fake_runner = self.root / "runner.py"
        fake_runner.write_text(
            "import pathlib, sys\n"
            "pathlib.Path('runner_called.txt').write_text(' '.join(sys.argv[1:]))\n",
            encoding="utf-8",
        )
        result = self._run(
            "--apply",
            "--days",
            "14",
            "--skip-archive",
            "--skip-opencode",
            "--skip-audit",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("python3 runner.py --prune-logs", result.stdout)
        marker = self.root / "runner_called.txt"
        self.assertTrue(marker.exists())
        self.assertEqual(marker.read_text(encoding="utf-8").strip(), "--prune-logs")


class TestCleanupArchive(CleanupScriptTestBase):
    def test_apply_archives_only_old_done_items_atomically(self) -> None:
        queues_dir = self.root / "custom-queues"
        queues_dir.mkdir()
        queue_path = queues_dir / "demo.json"
        old_done_a = {
            "task_id": "old-done-a",
            "title": "old a",
            "status": "done",
            "updated_at": _iso_days_ago(30),
        }
        old_done_b = {
            "task_id": "old-done-b",
            "title": "old b",
            "status": "done",
            "updated_at": _iso_days_ago(20),
        }
        recent_done = {
            "task_id": "recent-done",
            "title": "recent done",
            "status": "done",
            "updated_at": _iso_days_ago(2),
        }
        pending_old = {
            "task_id": "pending-old",
            "title": "pending",
            "status": "pending",
            "updated_at": _iso_days_ago(30),
        }
        in_progress_old = {
            "task_id": "in-progress-old",
            "title": "in progress",
            "status": "in_progress",
            "updated_at": _iso_days_ago(30),
        }
        blocked_old = {
            "task_id": "blocked-old",
            "title": "blocked",
            "status": "blocked",
            "updated_at": _iso_days_ago(30),
        }
        done_no_updated = {
            "task_id": "done-no-updated",
            "title": "missing timestamp",
            "status": "done",
        }
        queue_items = [
            old_done_a,
            pending_old,
            old_done_b,
            recent_done,
            in_progress_old,
            blocked_old,
            done_no_updated,
        ]
        _write_json(queue_path, queue_items)

        archive_dir = queues_dir / "archive"
        archive_dir.mkdir()
        archive_path = archive_dir / "demo.json"
        _write_json(
            archive_path,
            [
                {
                    "task_id": "old-done-a",
                    "title": "previously archived duplicate",
                    "status": "done",
                    "updated_at": _iso_days_ago(60),
                }
            ],
        )

        template_path = queues_dir / "_template.json"
        template_items = [
            {
                "task_id": "template-old-done",
                "status": "done",
                "updated_at": _iso_days_ago(30),
            }
        ]
        _write_json(template_path, template_items)

        state_path = self.root / "state" / "state.json"
        state_bytes = json.dumps(
            {
                "projects": {
                    "demo": {
                        "completed": [{"task_id": "old-done-a"}, {"task_id": "old-done-b"}]
                    }
                }
            }
        ).encode("utf-8")
        state_path.write_bytes(state_bytes)

        result = self._run(
            "--apply",
            "--days",
            "14",
            "--queues-dir",
            str(queues_dir),
            "--skip-logs",
            "--skip-opencode",
            "--skip-audit",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Archived 1 done item(s)", result.stdout)

        archived = json.loads(archive_path.read_text(encoding="utf-8"))
        archived_ids = [item["task_id"] for item in archived]
        self.assertEqual(archived_ids, ["old-done-a", "old-done-b"])
        self.assertEqual(archived[0]["title"], "previously archived duplicate")

        remaining = json.loads(queue_path.read_text(encoding="utf-8"))
        remaining_ids = [item["task_id"] for item in remaining]
        self.assertEqual(
            remaining_ids,
            [
                "pending-old",
                "recent-done",
                "in-progress-old",
                "blocked-old",
                "done-no-updated",
            ],
        )
        self.assertEqual(
            [i["task_id"] for i in json.loads(template_path.read_text(encoding="utf-8"))],
            ["template-old-done"],
        )
        self.assertEqual(state_path.read_bytes(), state_bytes)

        leftovers = [p for p in queues_dir.rglob("*.tmp")] + [
            p for p in archive_dir.rglob("*.tmp")
        ]
        self.assertEqual(leftovers, [])

    def test_apply_waits_for_runner_lock_and_rereads_preserving_wrapper(self) -> None:
        queues_dir = self.root / "custom-queues"
        queues_dir.mkdir()
        queue_path = queues_dir / "demo.json"
        wrapper = {
            "schema": 5,
            "meta": {"owner": "ops"},
            "tasks": [
                {
                    "task_id": "old-done",
                    "title": "old done",
                    "status": "done",
                    "updated_at": _iso_days_ago(30),
                    "custom": {"keep": True},
                },
                {"task_id": "pending-old", "title": "pending", "status": "pending"},
            ],
        }
        _write_json(queue_path, wrapper)
        archive_path = queues_dir / "archive" / "demo.json"

        holder_code = (
            "import json, pathlib, sys, time\n"
            "sys.path.insert(0, sys.argv[4])\n"
            "import runner\n"
            "qpath = pathlib.Path(sys.argv[1])\n"
            "ready = pathlib.Path(sys.argv[2])\n"
            "release = pathlib.Path(sys.argv[3])\n"
            "with runner.queue_lock(qpath):\n"
            "    ready.write_text('locked', encoding='utf-8')\n"
            "    deadline = time.time() + 15\n"
            "    while not release.exists() and time.time() < deadline:\n"
            "        time.sleep(0.02)\n"
            "    doc = json.loads(qpath.read_text(encoding='utf-8'))\n"
            "    doc['tasks'].append({'task_id': 'runner-added', 'title': 'Runner added', "
            "'status': 'pending', 'unknown_field': 'keep'})\n"
            "    tmp = qpath.with_name(qpath.name + '.holder.tmp')\n"
            "    tmp.write_text(json.dumps(doc, indent=2) + '\\n', encoding='utf-8')\n"
            "    tmp.replace(qpath)\n"
        )
        ready = self.root / "holder.ready"
        release = self.root / "holder.release"
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                holder_code,
                str(queue_path),
                str(ready),
                str(release),
                str(ROOT),
            ]
        )
        try:
            deadline = time.time() + 10
            while not ready.exists() and time.time() < deadline:
                time.sleep(0.02)
            self.assertTrue(ready.exists(), "holder failed to acquire runner.queue_lock")

            cleanup = subprocess.Popen(
                [
                    str(self.root / "cleanup.sh"),
                    "--apply",
                    "--days",
                    "14",
                    "--queues-dir",
                    str(queues_dir),
                    "--skip-logs",
                    "--skip-opencode",
                    "--skip-audit",
                ],
                cwd=self.root,
                env={
                    **os.environ,
                    "PATH": f"{self.bin_dir}:{os.environ.get('PATH', '')}",
                },
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )
            try:
                time.sleep(0.8)
                self.assertIsNone(
                    cleanup.poll(),
                    "cleanup.sh must block on the queue lock held by runner.py",
                )
                self.assertFalse(archive_path.exists())
                release.write_text("go", encoding="utf-8")
                out, err = cleanup.communicate(timeout=30)
            finally:
                if cleanup.poll() is None:
                    cleanup.kill()
                    cleanup.wait(timeout=5)
            self.assertEqual(cleanup.returncode, 0, err)
            self.assertIn("Archived 1 done item(s)", out)
        finally:
            if holder.poll() is None:
                holder.kill()
                holder.wait(timeout=5)

        archived = json.loads(archive_path.read_text(encoding="utf-8"))
        self.assertEqual([i["task_id"] for i in archived], ["old-done"])
        self.assertEqual(archived[0]["custom"], {"keep": True})

        doc = json.loads(queue_path.read_text(encoding="utf-8"))
        self.assertIsInstance(doc, dict)
        self.assertEqual(doc["schema"], 5)
        self.assertEqual(doc["meta"], {"owner": "ops"})
        self.assertEqual(
            [item["task_id"] for item in doc["tasks"]],
            ["pending-old", "runner-added"],
        )
        self.assertEqual(doc["tasks"][1]["unknown_field"], "keep")

    def test_apply_skips_queue_when_existing_archive_is_corrupt(self) -> None:
        queues_dir = self.root / "custom-queues"
        queues_dir.mkdir()
        queue_path = queues_dir / "demo.json"
        queue_data = [
            {
                "task_id": "old-done",
                "title": "old done",
                "status": "done",
                "updated_at": _iso_days_ago(30),
            }
        ]
        _write_json(queue_path, queue_data)
        queue_bytes = queue_path.read_bytes()

        archive_dir = queues_dir / "archive"
        archive_dir.mkdir()
        archive_path = archive_dir / "demo.json"
        corrupt_bytes = b"{not valid json"
        archive_path.write_bytes(corrupt_bytes)

        result = self._run(
            "--apply",
            "--days",
            "14",
            "--queues-dir",
            str(queues_dir),
            "--skip-logs",
            "--skip-opencode",
            "--skip-audit",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING", result.stdout)
        self.assertIn("Skipping demo.json", result.stdout)
        self.assertEqual(archive_path.read_bytes(), corrupt_bytes)
        self.assertEqual(queue_path.read_bytes(), queue_bytes)

    def test_apply_skips_queue_when_existing_archive_has_unexpected_shape(self) -> None:
        queues_dir = self.root / "custom-queues"
        queues_dir.mkdir()
        queue_path = queues_dir / "demo.json"
        _write_json(
            queue_path,
            [
                {
                    "task_id": "old-done",
                    "status": "done",
                    "updated_at": _iso_days_ago(30),
                }
            ],
        )
        queue_bytes = queue_path.read_bytes()

        archive_dir = queues_dir / "archive"
        archive_dir.mkdir()
        archive_path = archive_dir / "demo.json"
        _write_json(archive_path, {"unexpected": True})
        corrupt_bytes = archive_path.read_bytes()

        result = self._run(
            "--apply",
            "--days",
            "14",
            "--queues-dir",
            str(queues_dir),
            "--skip-logs",
            "--skip-opencode",
            "--skip-audit",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING", result.stdout)
        self.assertIn("Skipping demo.json", result.stdout)
        self.assertEqual(archive_path.read_bytes(), corrupt_bytes)
        self.assertEqual(queue_path.read_bytes(), queue_bytes)


class TestCleanupOpenCode(CleanupScriptTestBase):
    def _populate_opencode(self, old: float, recent: float) -> dict[str, pathlib.Path]:
        paths = {
            "old_log": self.opencode_dir / "log" / "opencode.log",
            "recent_log": self.opencode_dir / "log" / "today.log",
            "old_shell": self.opencode_dir / "shell" / "old-shell-dir",
            "old_snapshot": self.opencode_dir / "snapshot" / "old-snap",
            "old_worktree": self.opencode_dir / "worktree" / "old-wt",
            "recent_snapshot": self.opencode_dir / "snapshot" / "recent-snap",
            "db": self.opencode_dir / "opencode.db",
        }
        for key in ("old_log", "recent_log"):
            paths[key].parent.mkdir(parents=True, exist_ok=True)
            paths[key].write_text("data\n", encoding="utf-8")
        for key in ("old_shell", "old_snapshot", "old_worktree", "recent_snapshot"):
            paths[key].parent.mkdir(parents=True, exist_ok=True)
            paths[key].mkdir()
            (paths[key] / "child.txt").write_text("x\n", encoding="utf-8")
        paths["db"].write_bytes(b"sqlite-db-bytes")
        _set_mtime(paths["old_log"], old)
        _set_mtime(paths["old_shell"], old)
        _set_mtime(paths["old_snapshot"], old)
        _set_mtime(paths["old_worktree"], old)
        _set_mtime(paths["recent_log"], recent)
        _set_mtime(paths["recent_snapshot"], recent)
        _set_mtime(paths["db"], old)
        return paths

    def test_opencode_dry_run_and_apply_preserve_db(self) -> None:
        old = _old_ts(30)
        recent = time.time()
        paths = self._populate_opencode(old, recent)
        db_bytes = paths["db"].read_bytes()
        db_mtime = paths["db"].stat().st_mtime

        dry = self._run(
            "--days",
            "14",
            "--opencode-dir",
            str(self.opencode_dir),
            "--skip-logs",
            "--skip-archive",
            "--skip-audit",
        )
        self.assertEqual(dry.returncode, 0, dry.stderr)
        self.assertIn("Would remove", dry.stdout)
        self.assertTrue(paths["old_log"].exists())
        self.assertTrue(paths["old_shell"].exists())
        self.assertIn("opencode.db", dry.stdout)
        self.assertIn("NEVER deleted or modified", dry.stdout)

        applied = self._run(
            "--apply",
            "--days",
            "14",
            "--opencode-dir",
            str(self.opencode_dir),
            "--skip-logs",
            "--skip-archive",
            "--skip-audit",
        )
        self.assertEqual(applied.returncode, 0, applied.stderr)
        self.assertIn("opencode.db", applied.stdout)
        self.assertFalse(paths["old_log"].exists())
        self.assertFalse(paths["old_shell"].exists())
        self.assertFalse(paths["old_snapshot"].exists())
        self.assertFalse(paths["old_worktree"].exists())
        self.assertTrue(paths["recent_log"].exists())
        self.assertTrue(paths["recent_snapshot"].exists())
        self.assertTrue(paths["db"].exists())
        self.assertEqual(paths["db"].read_bytes(), db_bytes)
        self.assertEqual(paths["db"].stat().st_mtime, db_mtime)

    def test_opencode_refuses_cleanup_when_opencode_running(self) -> None:
        old = _old_ts(30)
        recent = time.time()
        paths = self._populate_opencode(old, recent)
        db_bytes = paths["db"].read_bytes()

        result = self._run(
            "--apply",
            "--days",
            "14",
            "--opencode-dir",
            str(self.opencode_dir),
            "--skip-logs",
            "--skip-archive",
            "--skip-audit",
            fake_pids="999999",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING", result.stdout)
        self.assertIn("opencode process(es) are running", result.stdout)
        self.assertIn("999999", result.stdout)
        self.assertTrue(paths["old_log"].exists())
        self.assertTrue(paths["old_shell"].exists())
        self.assertTrue(paths["old_snapshot"].exists())
        self.assertTrue(paths["old_worktree"].exists())
        self.assertEqual(paths["db"].read_bytes(), db_bytes)

    def test_opencode_refuses_cleanup_when_pgrep_fails(self) -> None:
        old = _old_ts(30)
        recent = time.time()
        paths = self._populate_opencode(old, recent)

        result = self._run(
            "--apply",
            "--days",
            "14",
            "--opencode-dir",
            str(self.opencode_dir),
            "--skip-logs",
            "--skip-archive",
            "--skip-audit",
            fake_pgrep_rc="2",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("WARNING", result.stdout)
        self.assertIn("could not determine whether opencode is running", result.stdout)
        self.assertTrue(paths["old_log"].exists())
        self.assertTrue(paths["old_shell"].exists())
        self.assertTrue(paths["old_snapshot"].exists())
        self.assertTrue(paths["old_worktree"].exists())
        self.assertTrue(paths["db"].exists())


class TestCleanupAudit(CleanupScriptTestBase):
    def _git(self, repo: pathlib.Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", "-C", str(repo), *args],
            capture_output=True,
            text=True,
            check=True,
        )

    def test_audit_is_strictly_report_only(self) -> None:
        repo = self.root / "repo"
        repo.mkdir()
        subprocess.run(["git", "init", "-b", "staging", str(repo)], check=True, capture_output=True)
        self._git(repo, "config", "user.email", "test@example.com")
        self._git(repo, "config", "user.name", "Test")
        (repo / "base.txt").write_text("v1\n", encoding="utf-8")
        self._git(repo, "add", ".")
        self._git(repo, "commit", "-m", "init")
        self._git(repo, "branch", "feature/wip")

        for idx, msg in enumerate(
            ("ao-interrupted-task-a", "ao-blocked-task-b", "manual-wip")
        ):
            (repo / "base.txt").write_text(f"change-{idx}\n", encoding="utf-8")
            self._git(repo, "stash", "push", "-m", msg)

        _write_json(
            self.root / "projects.json",
            {
                "projects": [
                    {"name": "demo", "path": str(repo), "branch": "staging", "enabled": True},
                    {"name": "disabled", "path": "/nonexistent", "branch": "staging", "enabled": False},
                ]
            },
        )

        stash_before = self._git(repo, "stash", "list").stdout
        branches_before = self._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").stdout

        result = self._run(
            "--apply",
            "--days",
            "14",
            "--skip-logs",
            "--skip-archive",
            "--skip-opencode",
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        out = result.stdout
        self.assertIn("Report-only", out)
        self.assertIn("ao-interrupted-task-a", out)
        self.assertIn("ao-blocked-task-b", out)
        self.assertIn("feature/wip", out)
        self.assertNotIn("manual-wip", out)
        self.assertNotIn("    - staging", out)
        self.assertNotIn("    - main", out)

        self.assertEqual(self._git(repo, "stash", "list").stdout, stash_before)
        self.assertEqual(
            self._git(repo, "for-each-ref", "--format=%(refname:short)", "refs/heads/").stdout,
            branches_before,
        )


class TestCleanupCli(CleanupScriptTestBase):
    def test_help_and_invalid_days(self) -> None:
        help_res = self._run("--help")
        self.assertEqual(help_res.returncode, 0)
        self.assertIn("Usage: ./cleanup.sh", help_res.stdout)

        bad = self._run("--days", "abc")
        self.assertEqual(bad.returncode, 2)
        self.assertIn("--days must be a non-negative integer", bad.stderr)


if __name__ == "__main__":
    unittest.main()
