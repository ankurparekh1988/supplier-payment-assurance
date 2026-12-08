#!/usr/bin/env bash
# Writes the release manifest for an apply that has just finished: what was applied, from
# which configuration and image, under which state serial and approval. Create-only, under
# release-manifests/<epoch>/<deployment>-<serial>.json; rollback (TF-04) starts from the
# previous one. No values of Terraform variables are recorded, only their names and a hash.
#
# Usage: scripts/window/release-manifest.sh <deployment> <plan file> <epoch>
# Runs in the deployment's directory after the apply, signed in as the applying identity.
set -euo pipefail

deployment="$1"
plan_file="$2"
epoch="$3"

serial="$(terraform state pull | jq -r '.serial')"
variable_names="$(env | grep '^TF_VAR_' | cut -d= -f1 | sort | paste -sd, -)"
variables_hash="$(env | grep '^TF_VAR_' | sort | sha256sum | cut -d' ' -f1)"

manifest="$(jq -n \
  --arg deployment "$deployment" \
  --arg epoch "$epoch" \
  --arg serial "$serial" \
  --arg config_sha "${GITHUB_SHA:?}" \
  --arg variable_names "$variable_names" \
  --arg variables_hash "$variables_hash" \
  --arg backend_key "$(source "${GITHUB_WORKSPACE:?}/scripts/lib/state-location.sh" && state_key "$deployment")" \
  --arg lock_hash "$(sha256sum .terraform.lock.hcl | cut -d' ' -f1)" \
  --arg terraform "$(terraform version -json | jq -r '.terraform_version')" \
  --arg image_digest "${TF_VAR_image_digest:-}" \
  --arg plan_hash "$(sha256sum "$plan_file" | cut -d' ' -f1)" \
  --arg run "${GITHUB_SERVER_URL:?}/${GITHUB_REPOSITORY:?}/actions/runs/${GITHUB_RUN_ID:?}/attempts/${GITHUB_RUN_ATTEMPT:?}" \
  --arg applied_at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  '{deployment: $deployment, epoch: $epoch, serial: ($serial | tonumber), config_sha: $config_sha,
    variable_names: ($variable_names | split(",")), variables_hash: $variables_hash,
    backend_key: $backend_key, lock_hash: $lock_hash, terraform: $terraform,
    image_digest: $image_digest, plan_hash: $plan_hash, approved_run: $run, applied_at: $applied_at}')"

name="$epoch/$deployment-$serial.json"
printf '%s\n' "$manifest" > "$RUNNER_TEMP/release-manifest.json"
az storage blob upload --auth-mode login --only-show-errors \
  --account-name "${TF_STATE_STORAGE_ACCOUNT:?}" --container-name release-manifests \
  --name "$name" --file "$RUNNER_TEMP/release-manifest.json" --overwrite false
echo "release manifest: $name"
