#!/usr/bin/env bash
# Writes the release manifest for an apply that has just finished: enough to reproduce it.
# The non-secret inputs themselves (variables and settings), the backend location, the state's
# lineage and serial, the configuration commit, lock file and provider versions, the plan's
# hash, the approving run, and, once the secrets exist, their immutable Key Vault version IDs
# (references, never values). Create-only, one per apply attempt:
# release-manifests/<epoch>/<deployment>-<stage>-<run>-<attempt>.json.
#
# Usage: scripts/window/release-manifest.sh <deployment> <stage> <plan file> <epoch>
# Runs in the deployment's directory after the apply, signed in as the applying identity, with
# VARS_JSON and TERRAFORM_SETTINGS (the non-secret inputs) in the environment.
set -euo pipefail

deployment="$1"
stage="$2"
plan_file="$3"
epoch="$4"

state="$(terraform state pull | jq -c '{lineage, serial}')"
outputs="$(terraform output -json | jq -c 'with_entries(.value |= .value)')"
refs="{}"
vault="$(jq -r '.key_vault_name // empty' <<< "$outputs")"
if [[ -n "$vault" && "$stage" =~ ^(apps|activate|deactivate)$ ]]; then
  # The imported secrets exist by now: record exactly which versions the apps resolve.
  refs="$(jq -n \
    --arg pseudonym "$(az keyvault secret show --vault-name "$vault" --name spa-pseudonym-key --query id -o tsv)" \
    --arg envelope "$(az keyvault secret show --vault-name "$vault" --name spa-envelope-key --query id -o tsv)" \
    '{"spa-pseudonym-key": $pseudonym, "spa-envelope-key": $envelope}')"
fi

# After azurerm's false delete failure: the first apply failed, and what the one recovery pass
# did (applied, nothing-live or recreated-jobs), with its own plan and the empty read, if any.
recovery=null
if [[ -n "${RECOVERY:-}" ]]; then
  second=""
  [[ -z "${SECOND_PLAN:-}" ]] || second="$(sha256sum "$SECOND_PLAN" | cut -d' ' -f1)"
  recovery="$(jq -n --arg outcome "$RECOVERY" --arg second "$second" --arg empty "${VERIFIED_EMPTY_AT:-}" \
    '{first_apply: "failed: azurerm false delete failure", outcome: $outcome,
      second_plan_hash: (if $second == "" then null else $second end),
      verified_empty_at: (if $empty == "" then null else $empty end)}')"
fi

manifest="$(jq -n \
  --arg deployment "$deployment" \
  --arg stage "$stage" \
  --arg epoch "$epoch" \
  --argjson vars "${VARS_JSON:?}" \
  --argjson settings "${TERRAFORM_SETTINGS:?}" \
  --argjson state "$state" \
  --argjson refs "$refs" \
  --arg backend_account "${TF_STATE_STORAGE_ACCOUNT:?}" \
  --arg backend_container "${TF_STATE_CONTAINER:?}" \
  --arg backend_key "$(source "${GITHUB_WORKSPACE:?}/scripts/lib/state-location.sh" && state_key "$deployment")" \
  --arg config_sha "${GITHUB_SHA:?}" \
  --arg workflow "${GITHUB_WORKFLOW_REF:?}" \
  --arg lock_hash "$(sha256sum .terraform.lock.hcl | cut -d' ' -f1)" \
  --argjson versions "$(terraform version -json | jq -c '{terraform: .terraform_version, providers: .provider_selections}')" \
  --arg plan_hash "$(sha256sum "$plan_file" | cut -d' ' -f1)" \
  --argjson recovery "$recovery" \
  --arg run "${GITHUB_SERVER_URL:?}/${GITHUB_REPOSITORY:?}/actions/runs/${GITHUB_RUN_ID:?}/attempts/${GITHUB_RUN_ATTEMPT:?}" \
  --arg environment "${APPROVAL_ENVIRONMENT:?}" \
  --arg applied_at "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  '{deployment: $deployment, stage: $stage, epoch: $epoch, applied_at: $applied_at,
    vars: $vars, settings: $settings, secure_refs: $refs,
    backend: {account: $backend_account, container: $backend_container, key: $backend_key},
    state: $state, config_sha: $config_sha, workflow: $workflow, lock_hash: $lock_hash,
    versions: $versions, plan_hash: $plan_hash, recovery: $recovery,
    approval: {run: $run, environment: $environment}}')"

name="$epoch/$deployment-$stage-$GITHUB_RUN_ID-$GITHUB_RUN_ATTEMPT.json"
printf '%s\n' "$manifest" > "$RUNNER_TEMP/release-manifest.json"
az storage blob upload --auth-mode login --only-show-errors \
  --account-name "$TF_STATE_STORAGE_ACCOUNT" --container-name release-manifests \
  --name "$name" --file "$RUNNER_TEMP/release-manifest.json" --overwrite false
echo "release manifest: $name"
