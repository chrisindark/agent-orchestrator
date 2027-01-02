"""Integration tests for git_push_staging.sh guardrails using temp git repos."""

import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT = REPO_ROOT / "git_push_staging.sh"


def run(cmd, cwd, check=True):
    return subprocess.run(
        cmd, cwd=cwd, check=check, capture_output=True, text=True
    )


def git(cwd, *args, check=True):
    return run(["git", *args], cwd=cwd, check=check)


def init_working_repo(path, branch="staging"):
    git(path, "init", "-b", branch)
    git(path, "config", "user.email", "test@example.invalid")
    git(path, "config", "user.name", "Test User")


def init_bare_origin(origin_path, work_path, branch="staging"):
    origin_path.mkdir(parents=True, exist_ok=True)
    git(origin_path, "init", "--bare", "-b", branch)
    git(work_path, "remote", "add", "origin", str(origin_path))


def commit_initial(work_path, branch="staging", filename="base.txt"):
    (work_path / filename).write_text("initial\n")
    git(work_path, "add", "-A")
    git(work_path, "commit", "-m", "initial")
    git(work_path, "push", "-u", "origin", branch)


def run_guard(work_path, message="test commit", branch="staging"):
    return subprocess.run(
        ["bash", str(SCRIPT), str(work_path), message, branch],
        capture_output=True,
        text=True,
    )


def head_sha(work_path):
    return git(work_path, "rev-parse", "HEAD").stdout.strip()


def init_clone(origin_path, clone_path, branch="staging"):
    subprocess.run(
        ["git", "clone", "-b", branch, str(origin_path), str(clone_path)],
        check=True,
        capture_output=True,
        text=True,
    )
    git(clone_path, "config", "user.email", "test@example.invalid")
    git(clone_path, "config", "user.name", "Test User")


def guard_result_payload(stdout):
    for line in stdout.splitlines():
        marker = "[git-guard] RESULT:"
        if marker in line:
            return json.loads(line.split(marker, 1)[1].strip())
    raise AssertionError(f"no structured git-guard result in output:\n{stdout}")


def run_push_only(work_path, branch="staging"):
    return subprocess.run(
        ["bash", str(SCRIPT), "--push-only", str(work_path), branch],
        capture_output=True,
        text=True,
    )


class GitGuardTests(unittest.TestCase):
    def test_refuses_wrong_branch(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            init_working_repo(work, branch="main")
            res = run_guard(work)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("REFUSING PUSH", res.stdout)
            self.assertIn("expected 'staging'", res.stdout)

    def test_refuses_missing_origin_remote(self):
        with tempfile.TemporaryDirectory() as tmp:
            work = Path(tmp) / "work"
            work.mkdir()
            init_working_repo(work)
            res = run_guard(work)
            self.assertNotEqual(res.returncode, 0)
            self.assertIn("no 'origin' remote configured", res.stdout)

    def test_refuses_blocked_filenames(self):
        blocked = {
            ".env": "SECRET=value\n",
            "private.pem": "not a real key\n",
            ".claude/settings.json": "{}\n",
        }
        for relpath, content in blocked.items():
            with self.subTest(path=relpath), tempfile.TemporaryDirectory() as tmp:
                origin = Path(tmp) / "origin.git"
                work = Path(tmp) / "work"
                work.mkdir()
                init_working_repo(work)
                init_bare_origin(origin, work)
                commit_initial(work)

                target = work / relpath
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_text(content)
                res = run_guard(work)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("REFUSING COMMIT", res.stdout)
                self.assertIn(relpath, res.stdout)

    def test_refuses_secret_patterns_in_staged_diff(self):
        tokens = {
            "TOKENROUTER_API_KEY": "TOKENROUTER_API_KEY" + "=" + "".join(["x"] * 16),
            "sk": "sk-" + "".join(["A1"] * 12),
            "ghp": "ghp_" + "".join(["b2"] * 15),
            "AKIA": "AKIA" + "".join(["C3"] * 8),
        }
        for name, token in tokens.items():
            with self.subTest(pattern=name), tempfile.TemporaryDirectory() as tmp:
                origin = Path(tmp) / "origin.git"
                work = Path(tmp) / "work"
                work.mkdir()
                init_working_repo(work)
                init_bare_origin(origin, work)
                commit_initial(work)

                (work / "notes.txt").write_text("token: " + token + "\n")
                before = head_sha(work)
                res = run_guard(work)
                self.assertNotEqual(res.returncode, 0)
                self.assertIn("potential secret token detected", res.stdout)
                self.assertEqual(head_sha(work), before)

    def test_clean_repo_exits_no_changes_code_without_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            work = Path(tmp) / "work"
            work.mkdir()
            init_working_repo(work)
            init_bare_origin(origin, work)
            commit_initial(work)
            before = head_sha(work)

            res = run_guard(work)
            self.assertEqual(res.returncode, 3, res.stdout + res.stderr)
            self.assertIn("No staged changes", res.stdout)
            self.assertIn("no_changes_to_commit", res.stdout)
            self.assertEqual(head_sha(work), before)
            self.assertEqual(git(work, "branch", "--show-current").stdout.strip(), "staging")
            self.assertEqual(git(work, "status", "--porcelain").stdout.strip(), "")

    def test_commits_and_pushes_to_bare_origin(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            work = Path(tmp) / "work"
            work.mkdir()
            init_working_repo(work)
            init_bare_origin(origin, work)
            commit_initial(work)

            (work / "new.txt").write_text("hello\n")
            res = run_guard(work, message="add new file")
            self.assertEqual(res.returncode, 0, res.stdout + res.stderr)

            local_head = head_sha(work)
            remote_head = git(origin, "rev-parse", "refs/heads/staging").stdout.strip()
            self.assertEqual(local_head, remote_head)
            subject = git(origin, "log", "-1", "--format=%s", "staging").stdout.strip()
            self.assertEqual(subject, "add new file")
            listing = git(origin, "ls-tree", "--name-only", "staging").stdout
            self.assertIn("new.txt", listing.splitlines())

    def test_push_failure_after_commit_exits_push_pending_and_push_only_retry_succeeds(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            work = Path(tmp) / "work"
            work.mkdir()
            init_working_repo(work)
            init_bare_origin(origin, work)
            commit_initial(work)
            before = head_sha(work)

            hook = origin / "hooks" / "pre-receive"
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text("#!/bin/sh\necho rejected by test hook >&2\nexit 1\n")
            hook.chmod(0o755)

            (work / "feature.txt").write_text("hello\n")
            res = run_guard(work, message="add feature")
            self.assertEqual(res.returncode, 4, res.stdout + res.stderr)
            self.assertIn("[git-guard] RESULT:", res.stdout)
            payload = guard_result_payload(res.stdout)
            self.assertEqual(payload["status"], "push_pending")
            self.assertEqual(payload["branch"], "staging")
            local_head = head_sha(work)
            self.assertEqual(payload["commit"], local_head)
            self.assertNotEqual(local_head, before)
            self.assertEqual(git(work, "log", "-1", "--format=%s").stdout.strip(), "add feature")
            self.assertEqual(git(work, "status", "--porcelain").stdout.strip(), "")
            # Remote did not advance; the local commit exists for retry.
            self.assertEqual(git(origin, "rev-parse", "refs/heads/staging").stdout.strip(), before)

            hook.unlink()
            retry = run_push_only(work)
            self.assertEqual(retry.returncode, 0, retry.stdout + retry.stderr)
            self.assertEqual(git(origin, "rev-parse", "refs/heads/staging").stdout.strip(), local_head)
            listing = git(origin, "ls-tree", "--name-only", "staging").stdout
            self.assertIn("feature.txt", listing.splitlines())

    def test_rebase_conflict_after_commit_exits_conflict_code_and_keeps_local_commit(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = Path(tmp) / "origin.git"
            work = Path(tmp) / "work"
            work.mkdir()
            init_working_repo(work)
            init_bare_origin(origin, work)
            commit_initial(work)

            other = Path(tmp) / "other"
            init_clone(origin, other)
            (other / "base.txt").write_text("remote change\n")
            git(other, "add", "-A")
            git(other, "commit", "-m", "remote base change")
            git(other, "push", "origin", "staging")

            (work / "base.txt").write_text("local change\n")
            res = run_guard(work, message="local conflict change")
            self.assertEqual(res.returncode, 5, res.stdout + res.stderr)
            self.assertIn("rebase conflict", res.stdout.lower())
            payload = guard_result_payload(res.stdout)
            self.assertEqual(payload["status"], "rebase_conflict")
            self.assertEqual(payload["commit"], head_sha(work))
            self.assertEqual(
                git(work, "log", "-1", "--format=%s").stdout.strip(),
                "local conflict change",
            )
            self.assertEqual(git(work, "status", "--porcelain").stdout.strip(), "")
            self.assertFalse((work / ".git" / "rebase-merge").exists())
            self.assertFalse((work / ".git" / "rebase-apply").exists())
            self.assertEqual(
                (work / "base.txt").read_text(encoding="utf-8"),
                "local change\n",
            )
            self.assertEqual(
                git(origin, "show", "staging:base.txt").stdout,
                "remote change\n",
            )


if __name__ == "__main__":
    unittest.main()
