#!/usr/bin/env bash
# A normal window open deploys exactly the commit it runs from, dispatched from main: the
# image and the workflow's migration, restore and verification tooling are one revision.
# Deploying an older commit is a rollback, its own reviewed procedure.
# Usage: scripts/window/same-revision.sh <requested sha>   (reads GITHUB_REF and GITHUB_SHA)
set -euo pipefail

requested="$1"
[[ "${GITHUB_REF:-}" == "refs/heads/main" ]] || { echo "::error::Dispatch from main only"; exit 1; }
[[ "$requested" =~ ^[0-9a-f]{40}$ ]] || { echo "::error::Give the full commit SHA"; exit 1; }
if [[ "$requested" != "${GITHUB_SHA:-}" ]]; then
  echo "::error::Deploy the commit this run is from (${GITHUB_SHA:-unknown}), not $requested"
  exit 1
fi
echo "One revision: $requested"
