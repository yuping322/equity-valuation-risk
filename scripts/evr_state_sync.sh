#!/usr/bin/env bash
set -euo pipefail

# Manage the isolated orphan state branch (default: evr-state) for GitHub Actions workflows.
# Usage:
#   scripts/evr_state_sync.sh prepare <state_dir> [branch]
#   scripts/evr_state_sync.sh commit  <state_dir> [branch] <commit_message>

usage() {
  echo "Usage:" >&2
  echo "  $0 prepare <state_dir> [branch]" >&2
  echo "  $0 commit  <state_dir> [branch] <commit_message>" >&2
  exit 2
}

if [ $# -lt 2 ]; then
  usage
fi

CMD="$1"
STATE_DIR="$2"
BRANCH="${3:-evr-state}"

case "$CMD" in
  prepare)
    if [ -z "${GITHUB_TOKEN:-}" ] || [ -z "${GITHUB_REPOSITORY:-}" ]; then
      echo "ERROR: GITHUB_TOKEN and GITHUB_REPOSITORY must be set for evr_state_sync.sh prepare." >&2
      exit 1
    fi
    mkdir -p "$STATE_DIR"
    git -C "$STATE_DIR" init -b "$BRANCH"
    git -C "$STATE_DIR" config user.name "github-actions[bot]"
    git -C "$STATE_DIR" config user.email "41898282+github-actions[bot]@users.noreply.github.com"
    if git -C "$STATE_DIR" remote get-url origin >/dev/null 2>&1; then
      git -C "$STATE_DIR" remote set-url origin "https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
    else
      git -C "$STATE_DIR" remote add origin "https://x-access-token:${GITHUB_TOKEN}@github.com/${GITHUB_REPOSITORY}.git"
    fi

    rc=0
    for attempt in 1 2 3; do
      rc=0
      git -C "$STATE_DIR" ls-remote --exit-code --heads origin "$BRANCH" >/dev/null 2>&1 || rc=$?
      if [ "$rc" -eq 0 ] || [ "$rc" -eq 2 ]; then
        break
      fi
      if [ "$attempt" -lt 3 ]; then
        echo "git ls-remote attempt ${attempt} failed (exit ${rc}); retrying..." >&2
        sleep $((attempt * 3))
      fi
    done

    if [ "$rc" -eq 0 ]; then
      fetched=0
      for attempt in 1 2 3; do
        if git -C "$STATE_DIR" fetch --depth=10 origin "$BRANCH"; then
          fetched=1
          break
        fi
        if [ "$attempt" -lt 3 ]; then
          echo "git fetch attempt ${attempt} failed; retrying..." >&2
          sleep $((attempt * 3))
        fi
      done
      if [ "$fetched" -ne 1 ]; then
        echo "ERROR: git fetch failed after 3 attempts for branch '${BRANCH}'." >&2
        exit 1
      fi
      git -C "$STATE_DIR" checkout -B "$BRANCH" FETCH_HEAD
      echo "Prepared existing state branch '${BRANCH}' in ${STATE_DIR}."
    elif [ "$rc" -eq 2 ]; then
      git -C "$STATE_DIR" checkout --orphan "$BRANCH"
      cat > "${STATE_DIR}/README.md" <<EOF
# EVR Persistent State Branch (\`${BRANCH}\`)

Automated persistent storage for \`equity-valuation-risk\` GitHub Actions workflows:

- \`weekly/\` — weekly 8-track snapshots (\`latest_snapshot.json\`, \`snapshot_YYYY-MM-DD.json\`) and \`reports/\`
- \`earnings/\` — SQLite earnings event store and \`reports/\`
- \`cases/\` — on-demand single-stock deep research archives (\`ledger.json\`, \`one_page_summary.md\`, \`ic_memo.md\`, \`manual_checklist.md\`)

Do not merge this branch into \`main\`.
EOF
      mkdir -p "${STATE_DIR}/weekly/reports" "${STATE_DIR}/earnings/reports" "${STATE_DIR}/cases"
      echo "Initialized new orphan state branch '${BRANCH}' in ${STATE_DIR}."
    else
      echo "ERROR: git ls-remote failed with exit code ${rc} for branch '${BRANCH}'." >&2
      exit "$rc"
    fi

    STATE_GITIGNORE="${STATE_DIR}/.gitignore"
    touch "$STATE_GITIGNORE"
    for pat in "*.sqlite-wal" "*.sqlite-shm" "*.sqlite-journal" "*.tmp" ".DS_Store"; do
      if ! grep -Fxq "$pat" "$STATE_GITIGNORE"; then
        echo "$pat" >> "$STATE_GITIGNORE"
      fi
    done
    ;;

  commit)
    if [ $# -lt 4 ]; then
      usage
    fi
    COMMIT_MSG="$4"
    if [ ! -d "${STATE_DIR}/.git" ]; then
      echo "Skipping state commit: ${STATE_DIR} is not an initialized git checkout." >&2
      exit 0
    fi
    git -C "$STATE_DIR" add -A
    if git -C "$STATE_DIR" diff --cached --quiet; then
      echo "No state changes to commit on '${BRANCH}'."
      exit 0
    fi
    git -C "$STATE_DIR" commit -m "$COMMIT_MSG"
    pushed=0
    for attempt in 1 2 3 4; do
      if git -C "$STATE_DIR" push origin "HEAD:${BRANCH}"; then
        pushed=1
        echo "Pushed state updates to origin/${BRANCH} (attempt ${attempt})."
        break
      fi
      if [ "$attempt" -lt 4 ]; then
        echo "Push attempt ${attempt} failed; fetching and rebasing onto origin/${BRANCH}..." >&2
        if ! git -C "$STATE_DIR" fetch --depth=20 origin "$BRANCH" || ! git -C "$STATE_DIR" rebase --autostash "origin/${BRANCH}"; then
          echo "Rebase onto origin/${BRANCH} failed on attempt ${attempt}; aborting rebase." >&2
          git -C "$STATE_DIR" rebase --abort 2>/dev/null || true
        fi
        sleep $((attempt * 3))
      fi
    done
    if [ "$pushed" -ne 1 ]; then
      echo "ERROR: Failed to push state updates to origin/${BRANCH} after 4 attempts." >&2
      exit 1
    fi
    ;;

  *)
    usage
    ;;
esac
