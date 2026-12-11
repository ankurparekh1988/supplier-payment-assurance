#!/usr/bin/env bash
# Starts one execution of a Container Apps job and waits for its outcome: success, or the
# step fails. Anything other than Succeeded within the time allowed is a failure.
# Usage: scripts/window/run-job.sh <resource group> <job> <timeout seconds> [start overrides...]
#   e.g. ... --command python --args "-m spa.jobs dispatch --startup"
set -euo pipefail

group="$1"
job="$2"
timeout="$3"
shift 3

execution="$(az containerapp job start --resource-group "$group" --name "$job" "$@" --query name -o tsv)"
[[ -n "$execution" ]] || { echo "::error::$job didn't start"; exit 1; }
echo "$job: execution $execution started"
# For later steps (the execution's logs), when run in Actions.
[[ -z "${GITHUB_OUTPUT:-}" ]] || echo "execution=$execution" >> "$GITHUB_OUTPUT"

deadline=$((SECONDS + timeout))
while :; do
  status="$(az containerapp job execution show --resource-group "$group" --name "$job" \
    --job-execution-name "$execution" --query 'properties.status' -o tsv)"
  case "$status" in
    Succeeded) echo "$job: $execution succeeded"; exit 0 ;;
    Failed | Stopped | Degraded) echo "::error::$job: $execution $status"; exit 1 ;;
  esac
  if (( SECONDS >= deadline )); then
    echo "::error::$job: $execution still $status after ${timeout}s"
    exit 1
  fi
  sleep 15
done
