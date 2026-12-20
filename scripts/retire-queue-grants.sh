#!/usr/bin/env bash
# The owner's exact queue transition on the retained platform, run once the deploy that added the
# worker's queue worker role has finished. It removes the worker's Message Processor assignment
# and the two roles granted by hand on the work queue, and nothing else, then checks that the
# scoped role is the worker's only grant that reaches the queue. Set
# TF_VAR_message_processor_retired=true in TERRAFORM_SETTINGS before deploy is re-enabled, or the
# next deploy would grant Message Processor again.
#
# Usage: scripts/retire-queue-grants.sh <reviewed commit SHA>   (reads .env like bootstrap.sh)
set -euo pipefail

reviewed="${1:-}"
repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
env_file="$repo_root/.env"

# .env fills in configuration; anything already set in the environment wins.
if [[ -f "$env_file" ]]; then
  preset_env="$(export -p | grep -v '^declare -[a-z]*r')"
  set -a
  # shellcheck disable=SC1090
  source "$env_file"
  set +a
  eval "$preset_env"
fi

required=(ARM_SUBSCRIPTION_ID SPA_WINDOW_RESOURCE_GROUP TF_VAR_github_repository TF_VAR_ledger_worker_principal_id)
missing=()
for name in "${required[@]}"; do
  [[ -n "${!name:-}" ]] || missing+=("$name")
done
if (( ${#missing[@]} )); then
  echo "Missing configuration: ${missing[*]}. Nothing was removed." >&2
  exit 1
fi

# Git Bash would rewrite Azure IDs, which start with "/subscriptions/", into Windows paths.
export MSYS2_ARG_CONV_EXCL="/subscriptions/"

current_subscription="$(az account show --query id -o tsv)"
if [[ "${current_subscription%$'\r'}" != "$ARM_SUBSCRIPTION_ID" ]]; then
  echo "Azure CLI is signed in to $current_subscription, but ARM_SUBSCRIPTION_ID is $ARM_SUBSCRIPTION_ID." >&2
  exit 1
fi

# shellcheck source=scripts/lib/deploy-guard.sh
source "$repo_root/scripts/lib/deploy-guard.sh"
(cd "$repo_root" && may_change_retained_platform "$reviewed") || exit 1

# One line of az output, or nothing when it isn't exactly one.
one() {
  local out
  out="$("$@")" || return 1
  out="${out//$'\r'/}"
  [[ -n "$out" && "$out" != *$'\n'* ]] && echo "$out"
}

prefix="${TF_VAR_name_prefix:-spa}"
group="$SPA_WINDOW_RESOURCE_GROUP"
group_id="/subscriptions/$ARM_SUBSCRIPTION_ID/resourceGroups/$group"
# The worker is the identity whose object ID the owner verified for the ledger grants.
if ! worker="$(one az identity show -g "$group" -n "id-$prefix-worker" --query principalId -o tsv)" ||
   [[ "$worker" != "$TF_VAR_ledger_worker_principal_id" ]]; then
  echo "id-$prefix-worker in $group isn't the verified worker ($TF_VAR_ledger_worker_principal_id). Nothing was removed." >&2
  exit 1
fi
if ! account="$(one az storage account list -g "$group" --query '[].id' -o tsv)"; then
  echo "$group must hold exactly one storage account (the queues'). Nothing was removed." >&2
  exit 1
fi
queue="$account/queueServices/default/queues/${SPA_QUEUE_WORK:-spa-work}"
if ! role="$(one az role definition list --custom-role-only true --scope "$group_id" \
               --name "$prefix Queue Worker" --query '[].id' -o tsv)"; then
  echo "The '$prefix Queue Worker' role doesn't exist: apply the bootstrap change first. Nothing was removed." >&2
  exit 1
fi

listing="$(mktemp -d)"
trap 'rm -rf "$listing"' EXIT
check() {
  (cd "$repo_root" && uv run --no-sync python scripts/window/queue_grants.py "$1" "$2" "$worker" "$queue" "$role")
}

az role assignment list --assignee "$worker" --all -o json > "$listing/before.json"
if ! ids="$(check retire "$listing/before.json")"; then
  echo "Nothing was removed." >&2
  exit 1
fi
if [[ -n "$ids" ]]; then
  echo "The queue worker role is granted on $queue. These old grants go:"
  echo "$ids"
  read -r -p "Remove exactly these? Type 'remove': " answer
  [[ "$answer" == "remove" ]] || { echo "Nothing was removed."; exit 1; }
  (cd "$repo_root" && may_change_retained_platform "$reviewed") || exit 1
  mapfile -t remove <<< "$ids"
  az role assignment delete --ids "${remove[@]}"
fi

az role assignment list --assignee "$worker" --all -o json > "$listing/after.json"
if ! check verify "$listing/after.json"; then
  echo "Stop: the old grants may have hidden a missing permission. To keep work moving, grant the" >&2
  echo "worker Storage Queue Data Contributor on $queue by hand, then escalate." >&2
  exit 1
fi
echo "Only the queue worker role reaches $queue. Set TF_VAR_message_processor_retired=true in"
echo "TERRAFORM_SETTINGS, re-enable the workflows, deploy, then run the hosted checks."
