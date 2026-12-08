#!/usr/bin/env bash
# The window's two keys live once in its vault: set when absent, never overwritten. A vault
# holding another version, or a value other than the environment's, stops the run: keys are
# never rotated silently under data already restored. Values are compared by hash and masked.
# Usage: scripts/window/vault-keys.sh <vault> ensure|check
#   (needs SPA_PSEUDONYM_KEY and SPA_ENVELOPE_KEY; signed in as gh-deploy)
set -euo pipefail

vault="$1"
mode="$2"
for pair in spa-pseudonym-key:SPA_PSEUDONYM_KEY spa-envelope-key:SPA_ENVELOPE_KEY; do
  name="${pair%%:*}"
  variable="${pair#*:}"
  wanted="${!variable:?}"
  exists="$(az keyvault secret list --vault-name "$vault" --only-show-errors \
    --query "[?ends_with(id, '/secrets/$name')] | length(@)" -o tsv)"
  if [[ "$exists" == "0" ]]; then
    if [[ "$mode" != "ensure" ]]; then
      echo "::error::$name isn't in the window's vault"; exit 1
    fi
    az keyvault secret set --vault-name "$vault" --name "$name" --value "$wanted" --output none
    echo "$name set"
    continue
  fi
  versions="$(az keyvault secret list-versions --vault-name "$vault" --name "$name" --only-show-errors \
    --query 'length(@)' -o tsv)"
  [[ "$versions" == "1" ]] || { echo "::error::$name has $versions versions: keys were rotated"; exit 1; }
  current="$(az keyvault secret show --vault-name "$vault" --name "$name" --only-show-errors --query value -o tsv)"
  echo "::add-mask::$current"
  if [[ "$(printf '%s' "$current" | sha256sum)" != "$(printf '%s' "$wanted" | sha256sum)" ]]; then
    echo "::error::$name in the vault differs from the environment's key: no silent rotation"; exit 1
  fi
  echo "$name unchanged"
done
