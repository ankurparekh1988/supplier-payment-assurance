#!/usr/bin/env bash
# Keeps only the allowlisted agent_check lines of one execution, from Log Analytics: codes,
# counts and the masked case reference. Each line must match a known form whole before it is
# written or shown; any other agent_check line is refused unseen, so no identifier can leak.
# Usage: scripts/hosted/agent-check-log.sh <resource group> <execution> <output file>
set -euo pipefail

group="$1"
execution="$2"
out="$3"
here="$(cd "$(dirname "$0")" && pwd)"
[[ "$execution" =~ ^[a-z0-9-]+$ ]] || { echo "::error::Not an execution name"; exit 1; }
# shellcheck source=agent-check-forms.sh
. "$here/agent-check-forms.sh"
# Where the job's own line starts: the result, the no-subject refusal, or a crash.
marker='agent_check[ .]|outbox\.job_failed command=agent-check '

az config set extension.use_dynamic_install=yes_without_prompt --only-show-errors > /dev/null
workspace="$(az resource list --resource-group "$group" \
  --resource-type Microsoft.OperationalInsights/workspaces --query '[0].name' -o tsv)"
customer="$(az monitor log-analytics workspace show --resource-group "$group" \
  --workspace-name "$workspace" --query customerId -o tsv)"
query="ContainerAppConsoleLogs_CL | where ContainerGroupName_s startswith '$execution'
| project TimeGenerated, Log_s | order by TimeGenerated asc"

deadline=$((SECONDS + ${SPA_LOG_WAIT_SECONDS:-1200}))
while :; do
  found="$(az monitor log-analytics query --workspace "$customer" --analytics-query "$query" -o json \
    | jq -r '.[].Log_s' | grep -oE "($marker).*" | sed 's/[[:space:]]*$//' || true)"
  if [[ -n "$found" ]] || (( SECONDS >= deadline )); then
    break
  fi
  sleep 60
done
kept=()
while IFS= read -r line; do
  [[ -n "$line" ]] || continue
  [[ "$line" =~ $check_line ]] \
    || { echo "::error::Refused an unexpected agent-check log line"; exit 1; }  # never echoed
  kept+=("$line")
done <<< "$found"
# Always rewritten, so a file left by an earlier run can never stand in for this one.
if (( ${#kept[@]} )); then printf '%s\n' "${kept[@]}" > "$out"; else : > "$out"; fi
cat "$out"
# A refusal or a crash is the execution's last word: keep it and fail at once.
if grep -qE '^(agent_check\.no_subject|outbox\.job_failed )' "$out"; then
  echo "::error::agent-check refused or failed"; exit 1
fi
[[ "$(grep -c '^agent_check result=' "$out" || true)" == "1" ]] \
  || { echo "::error::Expected exactly one agent_check result line"; exit 1; }
