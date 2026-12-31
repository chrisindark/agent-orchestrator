# ADR 0003: Deterministic Gates, Git Guard & Safe Recovery

## Status
Accepted (2026-12-31)

## Context
Unattended coding agents running in local repositories can introduce failing builds, stray edits, secret leaks, commits on the wrong branch, or orphaned worktrees after a crash or forced stop. Relying solely on LLM instructions for safety is brittle.

## Decision
1. **Run a deterministic test gate before review.** After `ao-coder` finishes each round, `runner.py` executes the task's (or project's) `test_cmd` with a 600s timeout. If it fails, `ao-reviewer` is skipped and the failure tail is fed back to `ao-coder` (up to `max_review_rounds`, default `3`).
2. **Enforce a separate shell commit/push guard (`git_push_staging.sh`).** It refuses to push when:
   - the current branch does not match `expected_branch` (default `staging`),
   - no `origin` remote exists,
   - `git status --porcelain` contains sensitive or local-agent paths (`.env`, credentials, SSH keys, `.pem`/`.key`, `.claude/`, `.repowise/`),
   - the staged diff matches obvious secret patterns (`TOKENROUTER_API_KEY`, `sk-...`, `ghp_...`, `AKIA...`), or
   - `git pull --rebase origin <branch>` hits a conflict (it aborts the rebase, keeps the commit locally, and never force-pushes).
3. **Require clean worktrees on `staging` by default.** `runner.py` skips dirty repos unless `--allow-dirty` is explicitly passed.
4. **Prevent overlapping runners and recover crashes safely.**
   - `runner.py` holds an exclusive non-blocking lock on `state/runner.lock` (`fcntl.flock`).
   - On startup after acquiring the lock, `recover_interrupted_state()` resets orphaned `in_progress` queue items back to `pending` (or `done`/`blocked` if already recorded in `state.json`), saves a `git diff` backup under `logs/`, and runs `git stash push -u` for any orphaned dirty `active_task` rather than discarding work.
   - Exhausted review rounds similarly save a patch file under `logs/` and stash changes before marking the task `blocked`.
5. **Support graceful and forced stops (`stop.sh`).** Default creates `state/stop.requested` so `runner.py` finishes the active task cleanly; `--force` kills the process tree and relies on step 4 for recovery on the next start.

## Consequences
- No automated task can commit to `main`/`master` or force-push over remote history.
- Failed or interrupted work is preserved in `git stash` and `logs/*.patch` instead of lost.
- Note that `git_push_staging.sh` uses heuristic regex scanning, not a full secret-scanning tool (e.g., gitleaks), and `ao-reviewer` uses the same model family as `ao-coder`; human PR review before merging `staging` into the default branch remains essential.
