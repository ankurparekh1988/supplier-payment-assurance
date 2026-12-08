#!/usr/bin/env bash
# Fails if a workflow or script could skip or break the Terraform state lease. Every plan of
# record, apply, destroy and state operation takes the lease; a stuck one stops and escalates.
# The guard that refuses these, and its test, are the only places allowed to name them.
set -euo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
cd "$repo_root"

pattern='-lock=(false|0|f)\b|force-unlock|state[[:space:]]+push'
allowed='^(scripts/lib/deploy-guard\.sh|scripts/tests/deploy-guard-test\.sh|scripts/ci/lock_bypass_lint\.sh):'

found="$(grep -rnEi -- "$pattern" .github/workflows scripts infra 2>/dev/null | grep -Ev "$allowed" || true)"
if [[ -n "$found" ]]; then
  echo "State lease bypass found:" >&2
  echo "$found" >&2
  exit 1
fi
echo "no state lease bypass"
