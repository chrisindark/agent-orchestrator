from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys
import tempfile
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
START_SCRIPT = ROOT / "start.sh"
STOP_SCRIPT = ROOT / "stop.sh"
STATUS_SCRIPT = ROOT / "status.sh"


class LifecycleScriptsTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = pathlib.Path(self._tmp.name)
        self.addCleanup(self._tmp.cleanup)
        for name in ("start.sh", "stop.sh", "status.sh"):
            shutil.copy2(ROOT / name, self.root / name)
        (self.root / "logs").mkdir()
        (self.root / "state").mkdir()
        # curl shim: pretend the proxy is already healthy so tests never start uvicorn.
        self.bin_dir = self.root / "_bin"
        self.bin_dir.mkdir()
        curl = self.bin_dir / "curl"
        curl.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        curl.chmod(0o755)
        self.port = str(59000 + (os.getpid() % 500))
        self.procs: list[subprocess.Popen[str]] = []
        self.addCleanup(self._cleanup_procs)

    def _cleanup_procs(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["PROXY_PORT"] = self.port
        if extra:
            env.update(extra)
        return env

    def _install_fake_python(self, runner_body: str) -> pathlib.Path:
        venv_bin = self.root / ".venv" / "bin"
        venv_bin.mkdir(parents=True, exist_ok=True)
        python = venv_bin / "python"
        python.write_text(
            f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n", encoding="utf-8"
        )
        python.chmod(0o755)
        runner = self.root / "runner.py"
        runner.write_text(runner_body, encoding="utf-8")
        return runner

    def _spawn_fake_watchdog(self, sleep_sec: int = 30) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"import time; time.sleep({sleep_sec})  # state/stop.requested logs/watchdog.log",
                str(self.root),
            ],
            text=True,
        )
        self.procs.append(proc)
        time.sleep(0.1)
        return proc

    def _run(self, script: str, *args: str, env_extra: dict[str, str] | None = None,
             timeout: float = 15.0) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["bash", str(self.root / script), *args],
            cwd=self.root,
            env=self._env(env_extra),
            capture_output=True,
            text=True,
            timeout=timeout,
        )

    def _wait_for(self, predicate, timeout: float = 10.0) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            if predicate():
                return True
            time.sleep(0.05)
        return predicate()

    def test_bash_syntax(self) -> None:
        scripts = [
            ROOT / "start.sh",
            ROOT / "stop.sh",
            ROOT / "git_push_staging.sh",
            ROOT / "status.sh",
            ROOT / "cleanup.sh",
        ]
        for script in scripts:
            result = subprocess.run(
                ["bash", "-n", str(script)], capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, f"{script.name}: {result.stderr}")

    def test_one_shot_flags_run_once_without_watchdog(self) -> None:
        invocations = self.root / "invocations.txt"
        self._install_fake_python(
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(invocations)!r})\n"
            "with p.open('a', encoding='utf-8') as fh:\n"
            "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
        )
        cases = [
            ["--once", "--no-push"],
            ["--dry-run"],
            ["--stats"],
            ["--prune-logs"],
            ["--project", "demo", "--requeue", "task-one"],
            ["--reconcile"],
        ]
        for args in cases:
            if invocations.exists():
                invocations.unlink()
            result = self._run("start.sh", *args)
            self.assertEqual(result.returncode, 0, f"{args}: {result.stderr}")
            self.assertIn("One-shot", result.stdout)
            self.assertEqual(
                invocations.read_text(encoding="utf-8").splitlines(),
                [" ".join(args)],
                f"one-shot {args} should invoke runner.py exactly once",
            )
            self.assertFalse((self.root / "watchdog.pid").exists(), args)
            watchdog_log = self.root / "logs" / "watchdog.log"
            if watchdog_log.exists():
                self.assertNotIn("starting runner.py", watchdog_log.read_text(encoding="utf-8"))

    def test_one_shot_rejected_while_watchdog_active(self) -> None:
        self._spawn_fake_watchdog()
        invocations = self.root / "invocations.txt"
        self._install_fake_python(
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(invocations)!r})\n"
            "p.write_text('ran')\n"
        )
        result = self._run("start.sh", "--once", "--no-push")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("cannot be combined with the running watchdog", result.stderr)
        self.assertFalse(invocations.exists())

    def test_status_detects_orphan_watchdog_via_pgrep(self) -> None:
        proc = self._spawn_fake_watchdog()
        result = self._run("status.sh")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(f"watchdog: RUNNING (PID {proc.pid})", result.stdout)

    def test_stop_force_kills_orphan_watchdog_without_runner_pid(self) -> None:
        proc = self._spawn_fake_watchdog()
        result = self._run("stop.sh", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Force-stopped watchdog", result.stdout)
        self.assertTrue(
            self._wait_for(lambda: proc.poll() is not None, timeout=5.0),
            "orphan watchdog should be terminated",
        )

    def test_stop_detects_orphan_proxy_and_removes_pid_file(self) -> None:
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"import time; time.sleep(30)  # uvicorn proxy:app --port {self.port}",
            ],
            text=True,
        )
        self.procs.append(proc)
        time.sleep(0.1)
        result = self._run("stop.sh", "--all", "--force")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("Force/quick-stopped proxy PID(s)", result.stdout)
        self.assertTrue(self._wait_for(lambda: proc.poll() is not None, timeout=5.0))
        self.assertFalse((self.root / "proxy.pid").exists())

    def test_stale_pid_files_are_validated_and_removed(self) -> None:
        unrelated = subprocess.Popen(["sleep", "30"], text=True)
        self.procs.append(unrelated)
        time.sleep(0.1)
        (self.root / "watchdog.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")
        (self.root / "proxy.pid").write_text(f"{unrelated.pid}\n", encoding="utf-8")

        status = self._run("status.sh")
        self.assertEqual(status.returncode, 0, status.stderr)
        self.assertIn("watchdog: STOPPED", status.stdout)
        self.assertIn("proxy: STOPPED", status.stdout)

        stop = self._run("stop.sh", "--force")
        self.assertEqual(stop.returncode, 0, stop.stderr)
        self.assertIsNone(unrelated.poll(), "unrelated PID must not be killed")
        self.assertFalse((self.root / "watchdog.pid").exists())
        self.assertFalse((self.root / "proxy.pid").exists())

    def test_start_detects_watchdog_via_pgrep_without_pid_file(self) -> None:
        proc = self._spawn_fake_watchdog()
        result = self._run("start.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Watchdog already running (PID {proc.pid})", result.stdout)
        self.assertEqual(
            (self.root / "watchdog.pid").read_text(encoding="utf-8").strip(),
            str(proc.pid),
        )

    def test_start_detects_orphan_runner_without_watchdog(self) -> None:
        self._install_fake_python("import time; time.sleep(30)\n")
        proc = subprocess.Popen(
            [sys.executable, str(self.root / "runner.py")], text=True
        )
        self.procs.append(proc)
        time.sleep(0.1)
        result = self._run("start.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("already running", result.stdout)
        self.assertIn("without a watchdog", result.stdout)
        self.assertFalse((self.root / "watchdog.pid").exists())

    def test_start_detects_runner_lock_without_runner_process(self) -> None:
        lock_path = self.root / "state" / "runner.lock"
        lock_path.write_text("", encoding="utf-8")
        holder = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import fcntl, sys, time\n"
                "fh = open(sys.argv[1], 'a+', encoding='utf-8')\n"
                "fcntl.flock(fh.fileno(), fcntl.LOCK_EX)\n"
                "print('locked', flush=True)\n"
                "time.sleep(30)\n",
                str(lock_path),
            ],
            stdout=subprocess.PIPE,
            text=True,
        )
        self.procs.append(holder)
        self.assertTrue(holder.stdout is not None)
        self.assertEqual(holder.stdout.readline().strip(), "locked")
        holder.stdout.close()
        result = self._run("start.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("state/runner.lock is held", result.stdout)
        self.assertFalse((self.root / "watchdog.pid").exists())

    def test_watchdog_backs_off_and_stops_after_max_retries(self) -> None:
        count_file = self.root / "count.txt"
        self._install_fake_python(
            "import pathlib, sys\n"
            f"p = pathlib.Path({str(count_file)!r})\n"
            "n = int(p.read_text()) if p.exists() else 0\n"
            "p.write_text(str(n + 1))\n"
            "sys.exit(1)\n"
        )
        result = self._run(
            "start.sh",
            env_extra={
                "AO_WATCHDOG_RETRY_BASE_SEC": "0",
                "AO_WATCHDOG_RETRY_MAX_SEC": "0",
                "AO_WATCHDOG_MAX_RETRIES": "2",
                "AO_WATCHDOG_HEALTHY_RUN_SEC": "9999",
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        log_path = self.root / "logs" / "watchdog.log"
        self.assertTrue(
            self._wait_for(
                lambda: log_path.exists()
                and "giving up after 3 failure(s)" in log_path.read_text(encoding="utf-8"),
                timeout=10.0,
            ),
            log_path.read_text(encoding="utf-8") if log_path.exists() else "no log",
        )
        self.assertEqual(count_file.read_text(encoding="utf-8"), "3")
        self.assertTrue(
            self._wait_for(
                lambda: not (self.root / "watchdog.pid").exists(), timeout=5.0
            ),
            "natural watchdog exit should clean watchdog.pid",
        )

    def test_watchdog_stops_cleanly_on_exit_zero(self) -> None:
        self._install_fake_python("import sys; sys.exit(0)\n")
        result = self._run(
            "start.sh",
            env_extra={
                "AO_WATCHDOG_RETRY_BASE_SEC": "0",
                "AO_WATCHDOG_RETRY_MAX_SEC": "0",
                "AO_WATCHDOG_MAX_RETRIES": "2",
                "AO_WATCHDOG_HEALTHY_RUN_SEC": "9999",
            },
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        log_path = self.root / "logs" / "watchdog.log"
        self.assertTrue(
            self._wait_for(
                lambda: log_path.exists()
                and "runner exited cleanly (exit 0)" in log_path.read_text(encoding="utf-8"),
                timeout=10.0,
            ),
            log_path.read_text(encoding="utf-8") if log_path.exists() else "no log",
        )
        self.assertTrue(
            self._wait_for(
                lambda: not (self.root / "watchdog.pid").exists(), timeout=5.0
            )
        )


if __name__ == "__main__":
    unittest.main()
