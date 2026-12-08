#!/usr/bin/env bash
# Waits until nothing in the window runs: no API replica, and no job execution (probes
# included) in any state other than Succeeded, Failed or Stopped, so Running, Processing,
# Degraded and Unknown all count as running. Fails at the deadline, or if Azure can't be read.
# Usage: scripts/window/drain.sh <resource group> <outputs.json> <timeout seconds>
set -euo pipefail

group="$1"
outputs="$2"
timeout="$3"

api="$(jq -r '.api_name // empty' "$outputs")"
mapfile -t jobs < <(jq -r '.job_names // {} | .[]' "$outputs")
deadline=$((SECONDS + timeout))
while :; do
  replicas=0
  if [[ -n "$api" ]]; then
    replicas="$(az containerapp replica list --name "$api" --resource-group "$group" --only-show-errors -o json | jq 'length')"
  fi
  running=0
  for job in "${jobs[@]}"; do
    n="$(az containerapp job execution list --name "$job" --resource-group "$group" --only-show-errors -o json \
      | jq '[.[] | select(.properties.status as $s | ["Succeeded", "Failed", "Stopped"] | index($s) | not)] | length')"
    running=$((running + n))
  done
  echo "API replicas: $replicas; job executions not finished: $running"
  if [[ "$replicas" == "0" && "$running" == "0" ]]; then
    exit 0
  fi
  if (( SECONDS >= deadline )); then
    echo "::error::Not drained after ${timeout}s. Nothing further runs; escalate." >&2
    exit 1
  fi
  sleep 30
done
