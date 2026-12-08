#!/usr/bin/env bash
# Tests scripts/window/same-revision.sh: an open deploys only the commit it runs from, from main.
# Usage: bash scripts/tests/same-revision-test.sh
set -uo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
failures=0
head="$(printf 'a%.0s' {1..40})"
older="$(printf 'b%.0s' {1..40})"

expect() {
  local want="$1" description="$2" ref="$3" sha="$4" requested="$5"
  GITHUB_REF="$ref" GITHUB_SHA="$sha" bash "$repo_root/scripts/window/same-revision.sh" "$requested" >/dev/null 2>&1
  local got=$?
  if [[ "$got" == "$want" ]]; then
    echo "ok   $description"
  else
    echo "FAIL $description: exit $got, expected $want"
    failures=$((failures + 1))
  fi
}

expect 0 "the run's own commit, from main"     refs/heads/main "$head" "$head"
expect 1 "an older commit (a rollback)"         refs/heads/main "$head" "$older"
expect 1 "dispatched from another branch"       refs/heads/topic "$head" "$head"
expect 1 "a short SHA"                          refs/heads/main "$head" "aaaaaaa"

if (( failures )); then
  echo "$failures failure(s)"
  exit 1
fi
echo "all passed"
