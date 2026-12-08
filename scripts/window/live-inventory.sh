#!/usr/bin/env bash
# Reads the window group's live resources and writes their IDs (lower case, sorted), refusing
# unless every one carries this window's epoch tag. Any error reading Azure fails: unknown is
# never taken for empty.
# Usage: scripts/window/live-inventory.sh <resource group> <epoch> <output file>
set -euo pipefail

group="$1"
epoch="$2"
out="$3"

az resource list --resource-group "$group" --only-show-errors -o json > "$out.json"
others="$(jq -r --arg e "$epoch" '[.[] | select(.tags.window_epoch != $e) | .id] | .[]' "$out.json")"
if [[ -n "$others" ]]; then
  echo "::error::Resources in $group not tagged with epoch $epoch:" >&2
  printf '%s\n' "$others" >&2
  exit 1
fi
jq -r '.[].id | ascii_downcase' "$out.json" | sort -u > "$out"
echo "$(wc -l < "$out") live resource(s) in epoch $epoch"
