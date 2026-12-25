#!/usr/bin/env bash
# Runs the one-time agent-check job once, by its fixed command, and keeps only its result.
# Refuses a rerun, a job template on another image, and an earlier execution still running;
# after the start it requires the execution itself on the authorized image. The job's own log
# is reduced to the allowlisted agent_check line: nothing else is copied.
# Usage: scripts/hosted/agent-check-run.sh <resource group> <job> <image digest> <run attempt> <output file>
set -euo pipefail

group="$1"
job="$2"
digest="$3"
attempt="$4"
out="$5"
here="$(cd "$(dirname "$0")" && pwd)"
[[ "$digest" =~ ^sha256:[0-9a-f]{64}$ ]] || { echo "::error::Not an image digest"; exit 1; }
[[ "$attempt" == "1" ]] || { echo "::error::A rerun is never implicit: start a new run"; exit 1; }

image="$(az containerapp job show --resource-group "$group" --name "$job" \
  --query 'properties.template.containers[0].image' -o tsv)"
[[ "$image" == *"@$digest" ]] \
  || { echo "::error::The job's template isn't the authorized image"; exit 1; }

running="$(az containerapp job execution list --resource-group "$group" --name "$job" -o json \
  | jq '[.[] | select(.properties.status != "Succeeded" and .properties.status != "Failed"
                    and .properties.status != "Stopped" and .properties.status != "Degraded")] | length')"
[[ "$running" == "0" ]] || { echo "::error::An earlier agent-check execution hasn't ended"; exit 1; }

started=0
bash "$here/../window/run-job.sh" "$group" "$job" 600 > "$out.start" || started=$?
cat "$out.start"
execution="$(sed -n 's/^.*: execution \([a-z0-9-]*\) started$/\1/p' "$out.start")"
rm -f "$out.start"
[[ -n "$execution" ]] || { echo "::error::agent-check didn't start"; exit 1; }

# After the start, so it can't prevent anything: it proves which image actually ran.
ran="$(az containerapp job execution show --resource-group "$group" --name "$job" \
  --job-execution-name "$execution" --query 'properties.template.containers[0].image' -o tsv)"
[[ "$ran" == *"@$digest" ]] \
  || { echo "::error::The execution didn't run the authorized image"; exit 1; }

bash "$here/agent-check-log.sh" "$group" "$execution" "$out"
(( started == 0 )) || { echo "::error::The agent-check execution failed"; exit 1; }
# A pass names all ten checks and all seven counts; a truncated line never passes.
codes="subject,qualify,reads,members,scope,base_tables,functions,views_unset,views_auditor,views_other_tenant"
keys="case_ref=[0-9a-f]{16} revision=[0-9]+ members=[0-9]+ flags=[0-9]+ distinct_names=[0-9]+ plain_names=[01] longest_name_bytes=[0-9]+"
grep -qxE "agent_check result=ok codes=$codes $keys" "$out" \
  || { echo "::error::agent-check did not pass every check"; exit 1; }
echo "agent-check: ok"
