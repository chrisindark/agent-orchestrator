#!/usr/bin/env bash
set -euo pipefail

NO_CHANGES_EXIT_CODE=3
PUSH_FAILED_EXIT_CODE=4
REBASE_CONFLICT_EXIT_CODE=5

PUSH_ONLY=0
if [[ "${1:-}" == "--push-only" ]]; then
  PUSH_ONLY=1
  REPO_DIR="${2:-}"
  COMMIT_MSG=""
  EXPECTED_BRANCH="${3:-staging}"
  if [[ -z "$REPO_DIR" ]]; then
    echo "Usage: git_push_staging.sh --push-only <repo_dir> [expected_branch]"
    exit 2
  fi
else
  REPO_DIR="${1:-}"
  COMMIT_MSG="${2:-}"
  EXPECTED_BRANCH="${3:-staging}"
  if [[ -z "$REPO_DIR" || -z "$COMMIT_MSG" ]]; then
    echo "Usage: git_push_staging.sh <repo_dir> <commit_message> [expected_branch]"
    exit 2
  fi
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

json_escape() {
  local value="$1"
  value="${value//\\/\\\\}"
  value="${value//\"/\\\"}"
  value="${value//$'\n'/ }"
  value="${value//$'\r'/ }"
  value="${value//$'\t'/ }"
  printf '%s' "$value"
}

emit_result() {
  local status="$1"
  local commit="$2"
  local error="${3:-}"
  local escaped
  escaped="$(json_escape "$error")"
  printf '[git-guard] RESULT: {"status":"%s","branch":"%s","commit":"%s","error":"%s"}\n' \
    "$status" "$EXPECTED_BRANCH" "$commit" "$escaped"
}

run_push_phase() {
  local commit_sha pull_out pull_rc unmerged push_out push_rc pull_error push_error label
  commit_sha="$(git rev-parse HEAD)"

  # Pull rebase safely; never force push
  if git ls-remote --exit-code --heads origin "$EXPECTED_BRANCH" >/dev/null 2>&1; then
    if pull_out="$(git pull --rebase origin "$EXPECTED_BRANCH" 2>&1)"; then
      :
    else
      pull_rc=$?
      unmerged="$(git diff --name-only --diff-filter=U 2>/dev/null || true)"
      git rebase --abort >/dev/null 2>&1 || true
      commit_sha="$(git rev-parse HEAD 2>/dev/null || true)"
      pull_error="${pull_out:0:400}"
      if [[ -n "$unmerged" || "$pull_out" == *CONFLICT* || "$pull_out" == *"could not apply"* ]]; then
        echo "[git-guard] ERROR: rebase conflict against origin/$EXPECTED_BRANCH; commit kept locally"
        emit_result "rebase_conflict" "$commit_sha" "$pull_error"
        return "$REBASE_CONFLICT_EXIT_CODE"
      fi
      echo "[git-guard] ERROR: pull --rebase against origin/$EXPECTED_BRANCH failed (rc=$pull_rc); local commit kept: $commit_sha"
      printf '%s\n' "$pull_out"
      emit_result "push_pending" "$commit_sha" "$pull_error"
      return "$PUSH_FAILED_EXIT_CODE"
    fi
  fi

  # Rebase may have rewritten the local commit; record the post-rebase hash.
  commit_sha="$(git rev-parse HEAD)"

  if push_out="$(git push origin "$EXPECTED_BRANCH" 2>&1)"; then
    label="${COMMIT_MSG:-$commit_sha}"
    echo "[git-guard] Pushed '$label' to origin/$EXPECTED_BRANCH"
    return 0
  else
    push_rc=$?
    push_error="${push_out:0:400}"
    echo "[git-guard] ERROR: git push to origin/$EXPECTED_BRANCH failed (rc=$push_rc); local commit kept: $commit_sha"
    printf '%s\n' "$push_out"
    emit_result "push_pending" "$commit_sha" "$push_error"
    return "$PUSH_FAILED_EXIT_CODE"
  fi
}

if [[ "$PUSH_ONLY" == "1" ]]; then
  if run_push_phase; then
    exit 0
  else
    PUSH_RC=$?
    exit "$PUSH_RC"
  fi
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

if run_push_phase; then
  exit 0
else
  PUSH_RC=$?
  exit "$PUSH_RC"
fi
