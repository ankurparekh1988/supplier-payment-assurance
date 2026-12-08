#!/usr/bin/env bash
# Finds the latest proved checkpoint and downloads it, checking the manifest against its proof.
# Usage: scripts/window/latest-proof.sh <data account> <directory>
# Prints "none" when no checkpoint was ever proved (the first window), else
# "<epoch> <generation>", with archive.dump, manifest.json and proof.json in <directory>.
# Signed in as an identity that may read checkpoint-status and window-checkpoints.
set -euo pipefail

account="$1"
directory="$2"
mkdir -p "$directory"

latest="$(az storage blob list --auth-mode login --only-show-errors --account-name "$account" \
  --container-name checkpoint-status --query 'sort_by(@, &properties.creationTime)[-1].name' -o tsv)"
if [[ -z "$latest" ]]; then
  echo none
  exit 0
fi

az storage blob download --auth-mode login --only-show-errors --account-name "$account" \
  --container-name checkpoint-status --name "$latest" --file "$directory/proof.json" >/dev/null
archive="$(jq -r '.archive' "$directory/proof.json")"
manifest="$(jq -r '.manifest' "$directory/proof.json")"
for blob in "$archive:archive.dump" "$manifest:manifest.json"; do
  az storage blob download --auth-mode login --only-show-errors --account-name "$account" \
    --container-name window-checkpoints --name "${blob%%:*}" --file "$directory/${blob#*:}" >/dev/null
done

# The manifest is the one the proof bound; the restore then checks the archive against it.
if [[ "$(sha256sum "$directory/manifest.json" | cut -d' ' -f1)" != "$(jq -r '.manifest_sha256' "$directory/proof.json")" ]]; then
  echo "The manifest differs from the one its proof bound; nothing is restored." >&2
  exit 1
fi
echo "$(jq -r '.epoch' "$directory/proof.json") $(jq -r '.generation' "$directory/proof.json")"
