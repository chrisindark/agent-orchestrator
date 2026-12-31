from __future__ import annotations

import json
import os
import pathlib
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from unittest import mock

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
                runner, "is_on_battery", return_value=True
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

            add_supply("BAT0", "Battery", status="Discharging")
            add_supply("AC", "Mains", online="0")
            self.assertIs(runner._linux_power_supply_on_battery(ps), True)

            (ps / "AC" / "online").write_text("1\n", encoding="utf-8")
            self.assertIs(runner._linux_power_supply_on_battery(ps), False)

            (ps / "AC" / "online").write_text("0\n", encoding="utf-8")
            (ps / "BAT0" / "status").write_text("Charging\n", encoding="utf-8")
            self.assertIs(runner._linux_power_supply_on_battery(ps), False)

            # USB-C/Wireless supply counts as external power even without a "Mains" node.
            (ps / "AC" / "online").write_text("0\n", encoding="utf-8")
            (ps / "BAT0" / "status").write_text("Discharging\n", encoding="utf-8")
            add_supply("USB-C", "USB", online="1")
            self.assertIs(runner._linux_power_supply_on_battery(ps), False)

            empty = pathlib.Path(tmp) / "missing"
            self.assertIsNone(runner._linux_power_supply_on_battery(empty))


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
        )
        runner.LOGS_DIR = self.tmp / "logs"
        runner.STATE_PATH = state_path
        runner.STATE_LOCK_PATH = state_path.with_name("state.lock")
        runner._LAST_LOGGED_SKIP.clear()

    def tearDown(self) -> None:
        runner.LOGS_DIR, runner.STATE_PATH, runner.STATE_LOCK_PATH = self.orig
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
        guard_results: list[tuple[int, str]] | None = None,
    ) -> mock.Mock:
        orig_run_cmd = runner.run_cmd
        test_codes = list(test_codes or [0])
        guard_results = list(guard_results or [(0, "")])

        def fake_run_cmd(
            cmd: list[str] | str,
            cwd: pathlib.Path,
            timeout: int,
            shell: bool = False,
        ) -> subprocess.CompletedProcess[str]:
            if isinstance(cmd, str):
                rc = test_codes.pop(0) if len(test_codes) > 1 else test_codes[0]
                return subprocess.CompletedProcess([cmd], rc, f"test rc={rc}\n", "")
            if cmd and str(cmd[0]) == str(runner.GIT_GUARD):
                rc, out = guard_results.pop(0) if len(guard_results) > 1 else guard_results[0]
                return subprocess.CompletedProcess(cmd, rc, out, "")
            return orig_run_cmd(cmd, cwd, timeout, shell=shell)

        return mock.patch.object(runner, "run_cmd", side_effect=fake_run_cmd)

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


if __name__ == "__main__":
    unittest.main()
