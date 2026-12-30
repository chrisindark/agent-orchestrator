#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="${1:-}"
COMMIT_MSG="${2:-}"
EXPECTED_BRANCH="${3:-staging}"

if [[ -z "$REPO_DIR" || -z "$COMMIT_MSG" ]]; then
  echo "Usage: git_push_staging.sh <repo_dir> <commit_message> [expected_branch]"
  exit 2
fi

cd "$REPO_DIR"

CURRENT_BRANCH="$(git branch --show-current)"
if [[ "$CURRENT_BRANCH" != "$EXPECTED_BRANCH" ]]; then
  echo "[git-guard] REFUSING PUSH: branch is '$CURRENT_BRANCH', expected '$EXPECTED_BRANCH'"
  exit 1
fi

if ! git remote get-url origin >/dev/null 2>&1; then
  echo "[git-guard] REFUSING PUSH: no 'origin' remote configured"
  exit 1
fi

# Block accidental secret or local agent metadata commits
BAD_FILES="$(git status --porcelain | awk '{print $NF}' | grep -E '(^|/)\.env($|\.)|credentials|id_rsa|id_ed25519|\.pem$|\.key$|(^\.claude/)|(^\.repowise/)' || true)"
if [[ -n "$BAD_FILES" ]]; then
  echo "[git-guard] REFUSING COMMIT: sensitive or local-tool files detected:"
  echo "$BAD_FILES"
  exit 1
fi

git add -A

if git diff --cached --quiet; then
  echo "[git-guard] No staged changes to commit."
  exit 0
fi

# Scan staged diff for obvious secret patterns
if git diff --cached | grep -qE '^\+.*(TOKENROUTER_API_KEY|sk-[A-Za-z0-9]{24,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16})'; then
  git reset -q
  echo "[git-guard] REFUSING COMMIT: potential secret token detected in staged diff"
  exit 1
fi

git commit -m "$COMMIT_MSG"

# Pull rebase safely; never force push
if git ls-remote --exit-code --heads origin "$EXPECTED_BRANCH" >/dev/null 2>&1; then
  if ! git pull --rebase origin "$EXPECTED_BRANCH"; then
    git rebase --abort >/dev/null 2>&1 || true
    echo "[git-guard] ERROR: rebase conflict against origin/$EXPECTED_BRANCH; commit kept locally"
    exit 1
  fi
fi

git push origin "$EXPECTED_BRANCH"
echo "[git-guard] Pushed '$COMMIT_MSG' to origin/$EXPECTED_BRANCH"
