#!/usr/bin/env bash
# Checks that a forward-merge commit carries exactly main's tree.
#
# What:      Compares two trees with git diff; PASS only if identical, else lists
#            each changed path. Read-only. Exit 0 pass, 1 fail, 2 usage.
# Called by: a human before pushing a forward-merge into experiment/dev-state;
#            tested by scripts/tests/forward-merge-check.sh (repo-checks.sh step 18).
# Calls:     git rev-parse, git diff.
# Flow:      local --no-ff merge → forward-merge-check.sh → PASS: push | FAIL: stop
#
# forward-merge-check.sh — compares a forward-merge's tree with main's (CLAUDE.md rule 11, ADR-021).
#
# Usage: scripts/forward-merge-check.sh <merge> <main>   (two commits or trees of the current repo)
#
# PASS only if the two trees are identical: the local --no-ff merge commit into experiment/dev-state must
# carry exactly main's tree. Any difference fails and is listed (path, added, deleted or changed; a mode or
# type change shows as a changed path). Read-only: it runs `git rev-parse` and `git diff` only.
#
# Exit codes: 0 pass; 1 fail (the differences are printed); 2 usage or an unreadable ref.
set -uo pipefail

[[ $# == 2 ]] || { echo "usage: forward-merge-check.sh <merge> <main>" >&2; exit 2; }
a=$(git rev-parse --verify --quiet "$1^{tree}") || { echo "forward-merge-check: cannot read $1" >&2; exit 2; }
b=$(git rev-parse --verify --quiet "$2^{tree}") || { echo "forward-merge-check: cannot read $2" >&2; exit 2; }

if [[ $a == "$b" ]]; then
  echo "PASS trees are identical ($a)"
  exit 0
fi

changed=$(git diff --name-status --no-renames "$a" "$b") || { echo "forward-merge-check: git diff failed" >&2; exit 2; }
echo "FAIL the trees differ ($a vs $b):"
sed 's/^/  /' <<<"$changed"
exit 1
