#!/usr/bin/env bash
# Prove the secret gate works, end to end through the production wrapper
# (gitleaks_scan.sh): it passes a clean repository, fails on a planted credential (even
# one removed in a later commit), and fails on a scanner error without reporting it as a
# leak. It also checks the binary's leak exit code, rule and redaction directly.
#
# The planted value is random, generated at run time and committed only into a
# throwaway repository in a temporary directory, never into this project; it is never
# printed, and the directory is deleted on exit.
set -euo pipefail

LEAK_EXIT=42
here="$(cd "$(dirname "$0")" && pwd)"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

command -v gitleaks >/dev/null || { echo "FAIL: gitleaks not installed"; exit 1; }

wrapper() {
  # Run the production gate against the throwaway repository; return its exit code.
  local rc=0
  GITLEAKS_REPORT="$work/wrapper-report.json" bash "$here/gitleaks_scan.sh" "$work/repo" \
    >"$work/wrapper.out" 2>&1 || rc=$?
  echo "$rc"
}

binary() {
  # The same binary flags as the wrapper, to check the leak exit code and rule directly.
  local rc=0
  gitleaks git --no-banner --redact --exit-code "$LEAK_EXIT" \
    --report-format json --report-path "$work/report.json" "$@" "$work/repo" \
    >/dev/null 2>"$work/stderr" || rc=$?
  echo "$rc"
}

git init --quiet --initial-branch=main "$work/repo"
git -C "$work/repo" config user.email "selftest@example.invalid"
git -C "$work/repo" config user.name "gitleaks self-test"

# 1. Clean control: the gate must pass.
echo "nothing secret here" > "$work/repo/notes.txt"
git -C "$work/repo" add -A && git -C "$work/repo" commit --quiet -m "clean"
rc="$(wrapper)"
[ "$rc" = 0 ] || { echo "FAIL: gate rejected a clean repository ($rc)"; cat "$work/wrapper.out"; exit 1; }

# 2. Plant a value matching gitleaks' enabled github-pat rule, then remove it again.
# Tracing off around the marker so it never reaches a log. No early-closing pipe here:
# `tr | head -c` would raise SIGPIPE and fail under pipefail.
{ set +x; } 2>/dev/null
random="$(head -c 4096 /dev/urandom | LC_ALL=C tr -dc 'A-Za-z0-9')"
marker="ghp_${random:0:36}"
unset random
[ "${#marker}" = 40 ] || { echo "FAIL: could not generate marker"; exit 1; }
printf 'token = "%s"\n' "$marker" > "$work/repo/settings.txt"
git -C "$work/repo" add -A && git -C "$work/repo" commit --quiet -m "planted"
git -C "$work/repo" rm --quiet settings.txt && git -C "$work/repo" commit --quiet -m "removed"

rc="$(wrapper)"
[ "$rc" = 1 ] || { echo "FAIL: gate did not fail on a planted leak ($rc)"; exit 1; }
grep -q "secret detected" "$work/wrapper.out" || { echo "FAIL: gate failed for the wrong reason"; exit 1; }

rc="$(binary)"
[ "$rc" = "$LEAK_EXIT" ] || { echo "FAIL: binary returned $rc, expected $LEAK_EXIT"; exit 1; }
grep -q '"RuleID": "github-pat"' "$work/report.json" || { echo "FAIL: expected rule github-pat"; exit 1; }
if grep -qF "$marker" "$work/report.json" "$work/wrapper-report.json" "$work/wrapper.out" "$work/stderr"; then
  echo "FAIL: output is not redacted"; exit 1
fi
unset marker

# 3. A scanner error (missing config) must fail the gate, and not be reported as a leak.
rc=0
GITLEAKS_CONFIG="$work/missing.toml" GITLEAKS_REPORT="$work/err-report.json" \
  bash "$here/gitleaks_scan.sh" "$work/repo" >"$work/wrapper.out" 2>&1 || rc=$?
[ "$rc" = 1 ] || { echo "FAIL: gate did not fail on a scanner error ($rc)"; exit 1; }
grep -q "gitleaks error" "$work/wrapper.out" || { echo "FAIL: scanner error reported as something else"; exit 1; }

echo "gitleaks self-test passed through the production gate: clean=pass, planted-then-removed=fail (github-pat, redacted), scanner-error=fail (not a leak)"
