#!/usr/bin/env bash
# Saves one campaign execution's console log, sanitized, from the platform's Log Analytics
# workspace: every line, in order, once the run's last line (campaign.finished or
# campaign.stopped) has arrived, or whatever arrived within 20 minutes (ingestion lags).
# Every GUID is masked except the two synthetic campaign tenants; e-mail addresses too.
# Usage: scripts/hosted/campaign-log.sh <resource group> <execution> <output file>
set -euo pipefail

group="$1"
execution="$2"
out="$3"
[[ "$execution" =~ ^[a-z0-9-]+$ ]] || { echo "::error::Not an execution name"; exit 1; }

az config set extension.use_dynamic_install=yes_without_prompt --only-show-errors > /dev/null
workspace="$(az resource list --resource-group "$group" \
  --resource-type Microsoft.OperationalInsights/workspaces --query '[0].name' -o tsv)"
customer="$(az monitor log-analytics workspace show --resource-group "$group" \
  --workspace-name "$workspace" --query customerId -o tsv)"
query="ContainerAppConsoleLogs_CL | where ContainerGroupName_s startswith '$execution'
| project TimeGenerated, Log_s | order by TimeGenerated asc"

deadline=$((SECONDS + ${SPA_LOG_WAIT_SECONDS:-1200}))
while :; do
  az monitor log-analytics query --workspace "$customer" --analytics-query "$query" -o json \
    | jq -r '.[].Log_s' > "$out.raw"
  if grep -qE 'campaign\.(finished|stopped)' "$out.raw" || (( SECONDS >= deadline )); then
    break
  fi
  sleep 60
done

# The campaign tenants are synthetic and named in the code; every other identifier is masked.
sed -E \
  -e 's/00000000-0000-4000-8000-00000000(a9a9|b9b9)/CAMPAIGN_TENANT_\1/g' \
  -e 's/[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}/<id>/g' \
  -e 's/[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}/<address>/g' \
  -e 's/CAMPAIGN_TENANT_(a9a9|b9b9)/00000000-0000-4000-8000-00000000\1/g' \
  "$out.raw" > "$out"
rm -f "$out.raw"
lines="$(wc -l < "$out")"
echo "$lines log line(s) for $execution"
grep -qE 'campaign\.(finished|stopped)' "$out" \
  || { echo "::error::The execution's last line hasn't arrived; rerun this step later"; exit 1; }
