#!/usr/bin/env bash
# Keeps only the allowlisted agent_check line of one execution, from Log Analytics: codes,
# counts and the masked case reference. No other line is copied, so no identifier can leak.
# Usage: scripts/hosted/agent-check-log.sh <resource group> <execution> <output file>
set -euo pipefail

group="$1"
execution="$2"
out="$3"
[[ "$execution" =~ ^[a-z0-9-]+$ ]] || { echo "::error::Not an execution name"; exit 1; }
pattern='agent_check (result=(ok|fail) codes=[a-z_,]+( [a-z_]+=[0-9a-f]+)*|\.no_subject)'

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
    | jq -r '.[].Log_s' | grep -oE "$pattern" || true)"
  if [[ -n "$found" ]] || (( SECONDS >= deadline )); then
    break
  fi
  sleep 60
done
printf '%s\n' "$found" | sed '/^$/d' > "$out"
cat "$out"
[[ "$(grep -c '^agent_check result=' "$out" || true)" == "1" ]] \
  || { echo "::error::Expected exactly one agent_check result line"; exit 1; }
