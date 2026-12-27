#!/bin/bash
# PreToolUse hook (create_pull_request, and Bash commands that open a PR with
# `gh`): runs the repo's checks automatically
# instead of relying on Claude to remember them — runs pre-commit (ruff
# format/check, ty check, pytest) across the repo and blocks PR creation until
# it's clean.
set -euo pipefail

if [ "${CLAUDE_CODE_REMOTE:-}" != "true" ]; then
  exit 0
fi

# Every Bash command comes through here; only act on ones that open a PR.
input=$(cat)
if [ "$(jq -r '.tool_name // empty' <<<"$input")" = "Bash" ]; then
  # Lines starting a `gh` command (also after ; & | or an opening bracket), so
  # text that merely mentions one doesn't count. Backslash-split calls are
  # joined first.
  gh_calls=$(jq -r '.tool_input.command // empty' <<<"$input" |
    sed -e ':a' -e '/\\$/N; s/\\\n/ /; ta' |
    grep -E '(^|[;&|(])[[:space:]]*gh +(pr +create|api)\b' || true)
  if ! grep -qE '\bgh +pr +create\b' <<<"$gh_calls" &&
    ! grep -E "\bgh +api\b.*\brepos/[^/ ]+/[^/ ]+/pulls([\"' ]|$)" <<<"$gh_calls" |
      grep -E -- ' (-f|-F|--field|--raw-field|--input|(-X|--method)[ =]?POST)' |
      grep -qvE -- '(-X|--method)[ =]?(GET|PATCH)'; then
    exit 0
  fi
fi

cd "$CLAUDE_PROJECT_DIR"

# pre-commit checks the working tree, so uncommitted edits could make it pass
# (or fail) on code the PR doesn't contain.
if ! git diff --quiet HEAD --; then
  git status --short --untracked-files=no >&2
  echo "Tracked files have uncommitted changes. Commit and push them (or revert them) before creating the pull request, so the checks run on what the PR contains." >&2
  exit 2
fi

if ! output=$(uv run pre-commit run --all-files 2>&1); then
  echo "$output" >&2
  if ! git diff --quiet HEAD --; then
    echo "pre-commit rewrote files (ruff format / ruff check --fix); review, commit and push those changes." >&2
  fi
  echo "pre-commit run --all-files failed. Fix the issues above before creating the pull request." >&2
  exit 2
fi
