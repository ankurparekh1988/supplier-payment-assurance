#!/usr/bin/env bash
# Connection settings for the window steps, from the platform outputs, for one identity.
# Usage: source scripts/window/db.sh <admin|migrator|checkpoint> <outputs.json>
# Needs AZURE_CLIENT_ID and AZURE_TENANT_ID (the signed-in workflow identity) and, for the
# administrator, SPA_ADMIN_NAME (gh-deploy's Entra name). Exports the SPA_* variables the
# step's module reads; no password anywhere: each connection gets a fresh Entra token.

role="$1"
outputs="$2"
fqdn="$(jq -r '.hosted_target.fqdn' "$outputs")"
database="$(jq -r '.hosted_target.database' "$outputs")"
[[ -n "$fqdn" && "$fqdn" != "null" ]] || { echo "No database server in the platform outputs." >&2; return 1; }

case "$role" in
  admin) prefix=SPA_PROVISION_; user="${SPA_ADMIN_NAME:?}" ;;
  migrator) prefix=SPA_MIGRATOR_; user=spa_migrator ;;
  checkpoint) prefix=SPA_CHECKPOINT_; user=spa_checkpoint ;;
  *) echo "Unknown role $role" >&2; return 2 ;;
esac

export "${prefix}DATABASE_URL=postgresql+asyncpg://${user}@${fqdn}:5432/${database}"
export "${prefix}DATABASE_AUTH=entra-oidc"
export "${prefix}AZURE_CLIENT_ID=${AZURE_CLIENT_ID:?}"
export "${prefix}AZURE_TENANT_ID=${AZURE_TENANT_ID:?}"
# probe-login reads the unprefixed settings: the identity being probed.
if [[ "$role" == "checkpoint" ]]; then
  export "SPA_DATABASE_URL=postgresql+asyncpg://${user}@${fqdn}:5432/${database}"
  export SPA_DATABASE_AUTH=entra-oidc
  export "SPA_AZURE_CLIENT_ID=${AZURE_CLIENT_ID}" "SPA_AZURE_TENANT_ID=${AZURE_TENANT_ID}"
fi
export SPA_DB_FQDN="$fqdn" SPA_DB_NAME="$database" SPA_DB_USER="$user"
