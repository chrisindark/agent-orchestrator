"""Regression tests for the start.sh / stop.sh / status.sh lifecycle scripts.

Each test copies the scripts into a temporary directory and drives them with
fake runner/watchdog/proxy processes so the real orchestrator state, logs,
queues, and running processes are never touched.
"""
from __future__ import annotations

import json
import os
import pathlib
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest

ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS = ("start.sh", "stop.sh", "status.sh")

# Fake helper process. Extra argv entries are used purely so its command line
# matches what the scripts look for via pgrep/ps.
FAKE_PROC_SCRIPT = """\
import os
import pathlib
import sys
import time

mode = sys.argv[1] if len(sys.argv) > 1 else "sleep"
if mode == "watchdog-reactive":
    root = pathlib.Path(os.environ["FAKE_ROOT"])
    sentinel = root / "state" / "stop.requested"
    pid_file = root / "watchdog.pid"
    deadline = time.time() + 30
    while time.time() < deadline:
        if sentinel.exists():
            try:
                sentinel.unlink()
            except FileNotFoundError:
                pass
            break
        time.sleep(0.05)
    try:
        if pid_file.exists() and pid_file.read_text(encoding="utf-8").strip() == str(os.getpid()):
            pid_file.unlink()
    except OSError:
        pass
else:
    time.sleep(30)
"""

RUNNER_WAITING_BODY = (
    "import pathlib, sys, time\n"
    "root = pathlib.Path(__file__).resolve().parent\n"
    "(root / 'runner_started').write_text('1')\n"
    "sentinel = root / 'state' / 'stop.requested'\n"
    "deadline = time.time() + 30\n"
    "while time.time() < deadline and not sentinel.exists():\n"
    "    time.sleep(0.05)\n"
    "sys.exit(0)\n"
)

RUNNER_RECORD_ARGS_BODY = (
    "import pathlib, sys\n"
    "p = pathlib.Path({path!r})\n"
    "with p.open('a', encoding='utf-8') as fh:\n"
    "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
)

RUNNER_MARKER_BODY = (
    "import pathlib\n"
    "pathlib.Path({path!r}).write_text('ran', encoding='utf-8')\n"
)


def _platform_supported() -> bool:
    return os.name == "posix" and sys.platform.startswith(("darwin", "linux"))


@unittest.skipUnless(_platform_supported(), "lifecycle script tests require macOS or Linux")
class LifecycleScriptsRegressionTest(unittest.TestCase):
    def setUp(self) -> None:
        if not all(shutil.which(tool) for tool in ("bash", "curl", "pgrep", "ps")):
            self.skipTest("requires bash, curl, pgrep, and ps")

        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = pathlib.Path(self._tmp.name)
        for name in SCRIPTS:
            shutil.copy2(ROOT / name, self.root / name)

        self.logs = self.root / "logs"
        self.logs.mkdir()
        self.state = self.root / "state"
        self.state.mkdir()

        self.helpers = self.root / "_helpers"
        self.helpers.mkdir()
        self.fake_proc = self.helpers / "fake_proc.py"
        self.fake_proc.write_text(FAKE_PROC_SCRIPT, encoding="utf-8")

        self.bin_dir = self.root / "_bin"
        self.bin_dir.mkdir()
        self._write_curl(0)
        self.port = str(59500 + (os.getpid() % 400))

        self.procs: list[subprocess.Popen[str]] = []
        # Kill anything still referencing this unique temp root, then tracked
        # children, before the temp directory is removed.
        self.addCleanup(self._cleanup_test_processes)
        self.addCleanup(self._cleanup_procs)

        self._install_python_wrapper()

    # -- helpers ---------------------------------------------------------

    def _write_curl(self, exit_code: int) -> None:
        curl = self.bin_dir / "curl"
        curl.write_text(f"#!/bin/sh\nexit {exit_code}\n", encoding="utf-8")
        curl.chmod(0o755)

    def _install_python_wrapper(self) -> None:
        venv_bin = self.root / ".venv" / "bin"
        venv_bin.mkdir(parents=True, exist_ok=True)
        python = venv_bin / "python"
        python.write_text(
            f"#!/bin/sh\nexec '{sys.executable}' \"$@\"\n", encoding="utf-8"
        )
        python.chmod(0o755)

    def _install_runner(self, body: str) -> pathlib.Path:
        runner = self.root / "runner.py"
        runner.write_text(body, encoding="utf-8")
        return runner

    def _env(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        env = os.environ.copy()
        env["PATH"] = f"{self.bin_dir}:{env.get('PATH', '')}"
        env["PROXY_PORT"] = self.port
        env["FAKE_ROOT"] = str(self.root)
        if extra:
            env.update(extra)
        return env

    def _watchdog_env(self) -> dict[str, str]:
        return {
            "AO_WATCHDOG_RETRY_BASE_SEC": "0",
            "AO_WATCHDOG_RETRY_MAX_SEC": "0",
            "AO_WATCHDOG_MAX_RETRIES": "2",
            "AO_WATCHDOG_HEALTHY_RUN_SEC": "9999",
        }

    def _run(
        self,
        script: str,
        *args: str,
        env_extra: dict[str, str] | None = None,
        timeout: float = 15.0,
    ) -> subprocess.CompletedProcess[str]:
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

    def _spawn_watchdog(self, *, reactive: bool = False) -> subprocess.Popen[str]:
        mode = "watchdog-reactive" if reactive else "sleep"
        proc = subprocess.Popen(
            [
                sys.executable,
                str(self.fake_proc),
                mode,
                str(self.root),
                "state/stop.requested",
                "logs/watchdog.log",
            ],
            text=True,
            env=self._env(),
        )
        self.procs.append(proc)
        time.sleep(0.15)
        return proc

    def _spawn_proxy(self) -> subprocess.Popen[str]:
        proc = subprocess.Popen(
            [
                sys.executable,
                str(self.fake_proc),
                "sleep",
                "uvicorn",
                "proxy:app",
                "--port",
                self.port,
            ],
            text=True,
            env=self._env(),
        )
        self.procs.append(proc)
        time.sleep(0.15)
        return proc

    def _spawn_runner(self, body: str) -> subprocess.Popen[str]:
        runner = self._install_runner(body)
        proc = subprocess.Popen(
            [sys.executable, str(runner)], text=True, env=self._env()
        )
        self.procs.append(proc)
        time.sleep(0.15)
        return proc

    def _reap_async(self, proc: subprocess.Popen[str]) -> None:
        # Without a wait() the exited child stays a zombie, which keep-alive
        # checks (kill -0) in stop.sh treat as still running.
        threading.Thread(target=proc.wait, daemon=True).start()

    def _cleanup_procs(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=2)

    def _cleanup_test_processes(self) -> None:
        try:
            listing = subprocess.run(
                ["ps", "-ww", "-eo", "pid=,command="],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return
        needle = str(self.root)
        for line in listing.splitlines():
            parts = line.strip().split(None, 1)
            if len(parts) != 2 or needle not in parts[1]:
                continue
            try:
                pid = int(parts[0])
            except ValueError:
                continue
            if pid == os.getpid():
                continue
            try:
                os.kill(pid, signal.SIGKILL)
            except OSError:
                pass

    def _kill_pidfile_process(self, pid_file: pathlib.Path) -> None:
        if not pid_file.exists():
            return
        try:
            pid = int(pid_file.read_text(encoding="utf-8").strip())
        except (OSError, ValueError):
            return
        if pid <= 0 or pid == os.getpid():
            return
        try:
            cmdline = subprocess.run(
                ["ps", "-ww", "-p", str(pid), "-o", "command="],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout
        except (OSError, subprocess.SubprocessError):
            return
        if str(self.root) not in cmdline:
            return
        try:
            os.kill(pid, signal.SIGTERM)
        except OSError:
            return
        deadline = time.time() + 2
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except OSError:
                return
            time.sleep(0.05)
        try:
            os.kill(pid, signal.SIGKILL)
        except OSError:
            pass

    # -- start.sh --------------------------------------------------------

    def test_start_is_idempotent_with_existing_watchdog(self) -> None:
        watchdog = self._spawn_watchdog()
        (self.root / "watchdog.pid").write_text(f"{watchdog.pid}\n", encoding="utf-8")
        marker = self.root / "runner_ran"
        self._install_runner(RUNNER_MARKER_BODY.format(path=str(marker)))

        for _ in range(2):
            result = self._run("start.sh")
            self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
            self.assertIn(
                f"Watchdog already running (PID {watchdog.pid})", result.stdout
            )
            self.assertEqual(
                (self.root / "watchdog.pid").read_text(encoding="utf-8").strip(),
                str(watchdog.pid),
            )
            self.assertFalse(marker.exists(), "idempotent start must not run runner.py")
        self.assertIsNone(watchdog.poll())

    def test_start_detects_watchdog_via_pgrep_without_pid_file(self) -> None:
        watchdog = self._spawn_watchdog()
        marker = self.root / "runner_ran"
        self._install_runner(RUNNER_MARKER_BODY.format(path=str(marker)))

        result = self._run("start.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn(f"Watchdog already running (PID {watchdog.pid})", result.stdout)
        self.assertEqual(
            (self.root / "watchdog.pid").read_text(encoding="utf-8").strip(),
            str(watchdog.pid),
        )
        self.assertFalse(marker.exists())

    def test_start_removes_stale_sentinel_before_launching_watchdog(self) -> None:
        (self.state / "stop.requested").write_text("stale\n", encoding="utf-8")
        marker = self.root / "runner_ran"
        self._install_runner(
            "import pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text('1', encoding='utf-8')\n"
            "sys.exit(0)\n"
        )
        self.addCleanup(self._kill_pidfile_process, self.root / "watchdog.pid")

        result = self._run("start.sh", env_extra=self._watchdog_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log_path = self.logs / "watchdog.log"
        self.assertTrue(
            self._wait_for(
                lambda: log_path.exists()
                and "runner exited cleanly (exit 0)" in log_path.read_text(encoding="utf-8"),
                timeout=10.0,
            ),
            log_path.read_text(encoding="utf-8") if log_path.exists() else "no log",
        )
        self.assertTrue(marker.exists(), "watchdog should launch runner despite stale sentinel")
        self.assertFalse((self.state / "stop.requested").exists())
        self.assertNotIn(
            "stop requested; exiting cleanly",
            log_path.read_text(encoding="utf-8"),
        )
        self.assertTrue(
            self._wait_for(
                lambda: not (self.root / "watchdog.pid").exists(), timeout=5.0
            )
        )

    def test_watchdog_exits_cleanly_on_max_tasks_exit_10(self) -> None:
        self._install_runner("import sys; sys.exit(10)\n")
        self.addCleanup(self._kill_pidfile_process, self.root / "watchdog.pid")

        result = self._run("start.sh", env_extra=self._watchdog_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        log_path = self.logs / "watchdog.log"
        self.assertTrue(
            self._wait_for(
                lambda: log_path.exists()
                and "max_tasks_per_run (exit 10)" in log_path.read_text(encoding="utf-8"),
                timeout=10.0,
            ),
            log_path.read_text(encoding="utf-8") if log_path.exists() else "no log",
        )
        self.assertTrue(
            self._wait_for(
                lambda: not (self.root / "watchdog.pid").exists(), timeout=5.0
            )
        )

    def test_watchdog_stops_cleanly_when_sentinel_requested(self) -> None:
        self._install_runner(RUNNER_WAITING_BODY)
        self.addCleanup(self._kill_pidfile_process, self.root / "watchdog.pid")

        result = self._run("start.sh", env_extra=self._watchdog_env())
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertTrue(
            self._wait_for(lambda: (self.root / "runner_started").exists(), timeout=10.0),
            "fake runner did not start",
        )
        (self.state / "stop.requested").write_text("stop\n", encoding="utf-8")

        log_path = self.logs / "watchdog.log"
        self.assertTrue(
            self._wait_for(
                lambda: log_path.exists()
                and "runner stopped gracefully; exiting watchdog"
                in log_path.read_text(encoding="utf-8"),
                timeout=10.0,
            ),
            log_path.read_text(encoding="utf-8") if log_path.exists() else "no log",
        )
        self.assertTrue(
            self._wait_for(
                lambda: not (self.root / "watchdog.pid").exists()
                and not (self.state / "stop.requested").exists(),
                timeout=5.0,
            )
        )

    def test_one_shot_no_proxy_flags_skip_proxy_startup(self) -> None:
        self._write_curl(1)  # proxy is NOT healthy; no uvicorn exists in temp .venv
        invocations = self.root / "invocations.txt"
        self._install_runner(
            RUNNER_RECORD_ARGS_BODY.format(path=str(invocations))
        )

        result = self._run("start.sh", "--stats")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("One-shot --stats detected", result.stdout)
        self.assertEqual(
            invocations.read_text(encoding="utf-8").splitlines(), ["--stats"]
        )
        self.assertFalse((self.root / "proxy.pid").exists())
        self.assertNotIn("uvicorn not found", result.stderr)

    def test_one_shot_once_requires_healthy_proxy(self) -> None:
        self._write_curl(1)
        marker = self.root / "runner_ran"
        self._install_runner(RUNNER_MARKER_BODY.format(path=str(marker)))

        result = self._run("start.sh", "--once")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("uvicorn not found", result.stderr)
        self.assertFalse(marker.exists())

    def test_one_shot_rejected_while_watchdog_active(self) -> None:
        self._spawn_watchdog()
        marker = self.root / "runner_ran"
        self._install_runner(RUNNER_MARKER_BODY.format(path=str(marker)))

        result = self._run("start.sh", "--once", "--no-push")
        self.assertEqual(result.returncode, 1, result.stdout + result.stderr)
        self.assertIn("cannot be combined with the running watchdog", result.stderr)
        self.assertFalse(marker.exists())

    # -- stop.sh ---------------------------------------------------------

    def test_stop_graceful_watchdog_waits_and_cleans_state(self) -> None:
        self._install_runner(RUNNER_WAITING_BODY)
        self.addCleanup(self._kill_pidfile_process, self.root / "watchdog.pid")

        started = self._run("start.sh", env_extra=self._watchdog_env())
        self.assertEqual(started.returncode, 0, started.stdout + started.stderr)
        self.assertTrue(
            self._wait_for(lambda: (self.root / "runner_started").exists(), timeout=10.0),
            "fake runner did not start",
        )

        result = self._run("stop.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Graceful stop requested", result.stdout)
        self.assertIn("Watchdog exited cleanly after", result.stdout)
        self.assertTrue(
            self._wait_for(
                lambda: not (self.root / "watchdog.pid").exists()
                and not (self.state / "stop.requested").exists(),
                timeout=5.0,
            )
        )
        log_path = self.logs / "watchdog.log"
        self.assertIn(
            "runner stopped gracefully; exiting watchdog",
            log_path.read_text(encoding="utf-8"),
        )

    def test_stop_no_wait_watchdog_returns_without_waiting(self) -> None:
        watchdog = self._spawn_watchdog()
        (self.root / "watchdog.pid").write_text(f"{watchdog.pid}\n", encoding="utf-8")

        result = self._run("stop.sh", "--no-wait")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Graceful stop requested", result.stdout)
        self.assertIn("will exit after active repo task(s) finish", result.stdout)
        self.assertTrue((self.state / "stop.requested").exists())
        self.assertIsNone(watchdog.poll(), "no-wait must not kill the watchdog")

    def test_stop_force_watchdog_kills_tree_and_removes_sentinel(self) -> None:
        watchdog = self._spawn_watchdog()
        (self.root / "watchdog.pid").write_text(f"{watchdog.pid}\n", encoding="utf-8")

        result = self._run("stop.sh", "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Force-stopped watchdog", result.stdout)
        self.assertTrue(self._wait_for(lambda: watchdog.poll() is not None, timeout=5.0))
        self.assertFalse((self.root / "watchdog.pid").exists())
        self.assertFalse((self.state / "stop.requested").exists())

    def test_stop_graceful_runner_without_watchdog_waits_and_cleans_sentinel(self) -> None:
        runner = self._spawn_runner(RUNNER_WAITING_BODY)
        self._reap_async(runner)
        self.assertTrue(
            self._wait_for(lambda: (self.root / "runner_started").exists(), timeout=5.0)
        )

        result = self._run("stop.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Graceful stop requested", result.stdout)
        self.assertIn("Runner stop wait finished after", result.stdout)
        self.assertTrue(self._wait_for(lambda: runner.poll() is not None, timeout=5.0))
        self.assertFalse((self.state / "stop.requested").exists())

    def test_stop_force_runner_without_watchdog_kills_and_cleans_sentinel(self) -> None:
        runner = self._spawn_runner("import time; time.sleep(30)\n")

        result = self._run("stop.sh", "--force")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Force-stopped runner PID(s)", result.stdout)
        self.assertTrue(self._wait_for(lambda: runner.poll() is not None, timeout=5.0))
        self.assertFalse((self.state / "stop.requested").exists())

    def test_stop_no_wait_runner_without_watchdog_keeps_process_and_sentinel(self) -> None:
        runner = self._spawn_runner("import time; time.sleep(30)\n")

        result = self._run("stop.sh", "--no-wait")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Returning now (no-wait; not an immediate kill)", result.stdout)
        self.assertTrue((self.state / "stop.requested").exists())
        self.assertIsNone(runner.poll(), "no-wait must not kill the runner")

    def test_stop_all_graceful_stops_orphan_proxy(self) -> None:
        proxy = self._spawn_proxy()
        self._reap_async(proxy)
        (self.root / "proxy.pid").write_text(f"{proxy.pid}\n", encoding="utf-8")

        result = self._run("stop.sh", "--all")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("No runner process found", result.stdout)
        self.assertIn("Proxy stopped after", result.stdout)
        self.assertTrue(self._wait_for(lambda: proxy.poll() is not None, timeout=5.0))
        self.assertFalse((self.root / "proxy.pid").exists())

    def test_stop_all_no_wait_quick_stops_orphan_proxy(self) -> None:
        proxy = self._spawn_proxy()
        (self.root / "proxy.pid").write_text(f"{proxy.pid}\n", encoding="utf-8")

        result = self._run("stop.sh", "--all", "--no-wait")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("Force/quick-stopped proxy PID(s)", result.stdout)
        self.assertTrue(self._wait_for(lambda: proxy.poll() is not None, timeout=5.0))
        self.assertFalse((self.root / "proxy.pid").exists())

    # -- status.sh -------------------------------------------------------

    def test_status_reports_processes_and_stopped_state(self) -> None:
        watchdog = self._spawn_watchdog()
        proxy = self._spawn_proxy()
        runner = self._spawn_runner("import time; time.sleep(30)\n")

        result = self._run("status.sh")
        self.assertEqual(result.returncode, 0, result.stdout + result.stderr)
        self.assertIn("=== PROCESSES ===", result.stdout)
        self.assertIn(f"watchdog: RUNNING (PID {watchdog.pid})", result.stdout)
        self.assertIn(f"proxy: RUNNING (PID {proxy.pid})", result.stdout)
        self.assertIn(f"runner: RUNNING (PID {runner.pid})", result.stdout)

        json_result = self._run("status.sh", "--json")
        self.assertEqual(json_result.returncode, 0, json_result.stdout + json_result.stderr)
        payload = json.loads(json_result.stdout)
        self.assertFalse(payload["status_helper"])
        for name, proc in (
            ("watchdog", watchdog),
            ("proxy", proxy),
            ("runner", runner),
        ):
            section = payload["processes"][name]
            self.assertTrue(section["running"], name)
            self.assertIn(str(proc.pid), section["pids"], name)

        for proc in (watchdog, proxy, runner):
            proc.terminate()
            proc.wait(timeout=2)

        stopped = self._run("status.sh")
        self.assertEqual(stopped.returncode, 0, stopped.stdout + stopped.stderr)
        self.assertIn("watchdog: STOPPED", stopped.stdout)
        self.assertIn("proxy: STOPPED", stopped.stdout)
        self.assertIn("runner: STOPPED", stopped.stdout)


@unittest.skipUnless(shutil.which("bash"), "bash is required")
class ShellSyntaxTest(unittest.TestCase):
    def test_all_shell_scripts_parse(self) -> None:
        scripts = sorted(ROOT.glob("*.sh"))
        names = {script.name for script in scripts}
        for required in (
            "start.sh",
            "stop.sh",
            "git_push_staging.sh",
            "status.sh",
            "cleanup.sh",
        ):
            self.assertIn(required, names)
        for script in scripts:
            result = subprocess.run(
                ["bash", "-n", str(script)], capture_output=True, text=True
            )
            self.assertEqual(result.returncode, 0, f"{script.name}: {result.stderr}")


if __name__ == "__main__":
    unittest.main()
