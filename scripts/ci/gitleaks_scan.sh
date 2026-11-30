#!/usr/bin/env bash
# Production secret gate: scan the complete git history reachable from HEAD of the
# target repository (default: current directory). On a pull request the checkout is
# the merge commit, so every PR commit, including secrets added then removed, is covered.
# Exit 0 = clean; 1 = leak found or scanner error (the job fails either way).
# Optional: GITLEAKS_CONFIG (config file), GITLEAKS_REPORT (report path).
set -euo pipefail

LEAK_EXIT=42
target="${1:-.}"
report="${GITLEAKS_REPORT:-gitleaks-report.json}"
extra=()
if [ -n "${GITLEAKS_CONFIG:-}" ]; then
  extra+=(--config "$GITLEAKS_CONFIG")
fi

# A shallow clone would silently skip history; refuse instead.
if [ "$(git -C "$target" rev-parse --is-shallow-repository)" != "false" ]; then
  echo "FAIL: shallow clone; checkout with fetch-depth: 0"; exit 1
fi

echo "scanning full history: $(git -C "$target" rev-list --count HEAD) commits reachable from $(git -C "$target" rev-parse --short HEAD)"
rc=0
gitleaks git --no-banner --redact --exit-code "$LEAK_EXIT" \
  --report-format json --report-path "$report" "${extra[@]}" "$target" || rc=$?

case "$rc" in
  0) echo "no leaks found" ;;
  "$LEAK_EXIT") echo "FAIL: secret detected (redacted report: $report)"; exit 1 ;;
  *) echo "FAIL: gitleaks error (exit $rc)"; exit 1 ;;
esac
