#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="${1:-}"
COMMIT_MSG="${2:-}"
EXPECTED_BRANCH="${3:-staging}"
NO_CHANGES_EXIT_CODE=3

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
is_blocked_path() {
  local path="$1"
  case "$path" in
    .claude/*|*/.claude/*|.repowise/*|*/.repowise/*)
      return 0
      ;;
    *.pem|*.key)
      return 0
      ;;
    .env|.env.*|*/.env|*/.env.*)
      case "$path" in
        *.env.example|*.env.sample|*.env.template)
          return 1
          ;;
      esac
      return 0
      ;;
    *credentials*|*id_rsa*|*id_ed25519*)
      return 0
      ;;
  esac
  return 1
}

BAD_FILES=""
while IFS= read -r -d '' entry; do
  if [[ ${#entry} -lt 4 ]]; then
    continue
  fi
  status="${entry:0:2}"
  path="${entry:3}"
  if is_blocked_path "$path"; then
    BAD_FILES+="$path"$'\n'
  fi
  if [[ "${status:0:1}" == "R" || "${status:0:1}" == "C" || "${status:1:1}" == "R" || "${status:1:1}" == "C" ]]; then
    IFS= read -r -d '' orig_path || orig_path=""
    if [[ -n "$orig_path" ]] && is_blocked_path "$orig_path"; then
      BAD_FILES+="$orig_path"$'\n'
    fi
  fi
done < <(git status --porcelain -z --untracked-files=all)

if [[ -n "$BAD_FILES" ]]; then
  echo "[git-guard] REFUSING COMMIT: sensitive or local-tool files detected:"
  printf '%s' "$BAD_FILES"
  exit 1
fi

git add -A

if git diff --cached --quiet; then
  echo "[git-guard] No staged changes to commit (no_changes_to_commit)."
  exit "$NO_CHANGES_EXIT_CODE"
fi

# Scan staged diff for obvious secret patterns (require a non-empty value for the API key name)
if git diff --cached | grep -qE '^\+.*(TOKENROUTER_API_KEY[[:space:]]*[=:][[:space:]]*[^[:space:]#]|sk-[A-Za-z0-9]{24,}|ghp_[A-Za-z0-9]{30,}|AKIA[0-9A-Z]{16})'; then
  git reset -q
  echo "[git-guard] REFUSING COMMIT: potential secret token detected in staged diff"
  exit 1
fi

# Optional local gitleaks scan (never required to be installed)
if [[ "${AO_SKIP_GITLEAKS:-}" != "1" ]] && command -v gitleaks >/dev/null 2>&1; then
  if ! gitleaks protect --staged --no-banner --redact; then
    git reset -q
    echo "[git-guard] REFUSING COMMIT: gitleaks detected potential secret in staged diff"
    exit 1
  fi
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
