#!/usr/bin/env bash
# Prints how many runs of the window operations, other than this one, are running or waiting.
# GitHub keeps one pending run per concurrency group and cancels it when a newer one queues, so
# a scheduled operation checks this first and stands back rather than replace the owner's.
# Usage: scripts/window/other-operations.sh   (needs GH_TOKEN with actions: read)
set -euo pipefail

count=0
for workflow in window-open.yml window-close.yml teardown.yml maintain.yml reaper.yml; do
  for status in in_progress queued waiting pending requested; do
    n="$(gh api "repos/$GITHUB_REPOSITORY/actions/workflows/$workflow/runs?status=$status&per_page=50" \
      --jq "[.workflow_runs[] | select(.id != $GITHUB_RUN_ID)] | length")"
    count=$((count + n))
  done
done
echo "$count"
