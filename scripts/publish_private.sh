#!/usr/bin/env bash
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${REPO_DIR}"

GH_LOGIN="$(gh api user --jq '.login')"
REPO_NAME="${1:-pure-gemini}"

if gh repo view "${GH_LOGIN}/${REPO_NAME}" >/dev/null 2>&1; then
  IS_PRIVATE="$(gh repo view "${GH_LOGIN}/${REPO_NAME}" --json isPrivate --jq '.isPrivate')"
  VISIBILITY="$(gh repo view "${GH_LOGIN}/${REPO_NAME}" --json visibility --jq '.visibility')"
  if [ "${IS_PRIVATE}" != "true" ] || [ "${VISIBILITY}" != "PRIVATE" ]; then
    echo "ERROR: PUBLIC_REPO_CONFLICT_BLOCKED — ${GH_LOGIN}/${REPO_NAME} already exists with isPrivate=${IS_PRIVATE} (visibility=${VISIBILITY})." >&2
    echo "Refusing to set origin or push private code to a non-private repository!" >&2
    exit 1
  fi
  echo ">>> Verified existing PRIVATE repository ${GH_LOGIN}/${REPO_NAME}; setting origin and pushing..."
  git remote remove origin 2>/dev/null || true
  git remote add origin "https://github.com/${GH_LOGIN}/${REPO_NAME}.git"
  git push -u origin main --tags
else
  echo ">>> Creating PRIVATE repository ${GH_LOGIN}/${REPO_NAME} and pushing..."
  gh repo create "${REPO_NAME}" \
    --private \
    --source=. \
    --remote=origin \
    --description "Antigravity-grade local engineering harness for AI coding agents: kqueue zero-idle IPC, O(dirty) Git tree hashing, SQLite WAL incremental AST + dual-FTS5 search, headless UI probe, and interactive diff review." \
    --push
  git push origin --tags
fi

echo ">>> Done! Private repository URL:"
gh repo view "${GH_LOGIN}/${REPO_NAME}" --json url,isPrivate,visibility --jq '"  \(.url) (isPrivate=\(.isPrivate), visibility=\(.visibility))"'
