#!/usr/bin/env bash
# The owner's exact queue transition on the retained platform, run once the deploy that added the
# worker's queue worker role has finished and that grant has had time to take effect. It removes
# the worker's Message Processor assignment and the two roles granted by hand, all assigned
# directly on the work queue, and nothing else (scripts/window/queue_grants.py).
#
# Before removing anything it reads the worker's effective access: the role's definition, the
# worker's own assignments, every assignment Azure says reaches the queue (inherited ones
# included) and the worker's group memberships. The two assignment listings must agree. It reads
# them again after the owner confirms, and removes nothing if the replacement or the set
# changed, or anything can't be read. Afterwards that same replacement must be the worker's
# only access.
# Set TF_VAR_message_processor_retired=true in TERRAFORM_SETTINGS before deploy is re-enabled,
# or the next deploy would grant Message Processor again.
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
worker="$(verified_worker)" || exit 1

prefix="${TF_VAR_name_prefix:-spa}"
group="$SPA_WINDOW_RESOURCE_GROUP"
group_id="/subscriptions/$ARM_SUBSCRIPTION_ID/resourceGroups/$group"
account="$(az storage account list -g "$group" --query '[].id' -o tsv)" || account=""
account="${account//$'\r'/}"
if [[ -z "$account" || "$account" == *$'\n'* ]]; then
  echo "$group must hold exactly one storage account (the queues'). Nothing was removed." >&2
  exit 1
fi
queue="$account/queueServices/default/queues/${SPA_QUEUE_WORK:-spa-work}"

listing="$(mktemp -d)"
trap 'rm -rf "$listing"' EXIT

# Reads what Azure reports about the worker's queue access into a new directory and prints its
# path. A read that fails leaves its file out, so the check reports the access as unverified.
collect() {
  local dir
  dir="$(mktemp -d "$listing/evidence.XXXXXX")"
  az role definition list --custom-role-only true --scope "$group_id" --name "$prefix Queue Worker" \
    -o json > "$dir/role.json" || rm -f "$dir/role.json"
  az role assignment list --assignee "$worker" --all -o json > "$dir/direct.json" || rm -f "$dir/direct.json"
  az role assignment list --scope "$queue" --include-inherited -o json > "$dir/effective.json" ||
    rm -f "$dir/effective.json"
  if ! az rest --method get \
      --url "https://graph.microsoft.com/v1.0/servicePrincipals/$worker/transitiveMemberOf?\$select=id" \
      > "$dir/groups.json"; then
    rm -f "$dir/groups.json"
    # Where Graph can't be read, only the owner's explicit check in Entra, naming this worker,
    # stands in for it: SPA_OWNER_VERIFIED_NO_GROUPS=<the worker's object ID>.
    if [[ "${SPA_OWNER_VERIFIED_NO_GROUPS:-}" == "$worker" ]]; then
      echo "Group memberships: none, as the owner verified in Entra (Graph couldn't be read)." >&2
      echo '{"value": []}' > "$dir/groups.json"
    fi
  fi
  echo "$dir"
}

# Python on Windows ends lines with "\r\n"; the carriage returns go, so IDs compare and reach az
# exactly. The check's own status is kept.
check() {
  local out status=0
  out="$(uv run --no-sync --project "$repo_root" python "$repo_root/scripts/window/queue_grants.py" \
    "$1" "$2" "$worker" "$queue" "$prefix")" || status=$?
  [[ -z "$out" ]] || printf '%s\n' "${out//$'\r'/}"
  return "$status"
}

# Stops with the residual state listed by the last check, and nothing restored.
stop() {
  echo "Stop: $1. The state above is what remains." >&2
  echo "Keep every operation workflow paused and escalate; restoring any queue right needs the" >&2
  echo "owner's specific authorization for a verified need." >&2
  exit 1
}

# The plan names the replacement it relies on ("keep <ID>"), then each old grant ("remove <ID>").
if ! plan="$(check retire "$(collect)")" || [[ "$plan" != "keep "* ]]; then
  echo "Nothing was removed." >&2
  exit 1
fi
mapfile -t lines <<< "$plan"
keep="${lines[0]}"
remove=("${lines[@]:1}")
remove=("${remove[@]#remove }")
if (( ${#remove[@]} )); then
  echo "The queue worker role is in place on $queue (${keep#keep }). These old grants go:"
  printf '%s\n' "${remove[@]}"
  read -r -p "Remove exactly these? Type 'remove': " answer
  [[ "$answer" == "remove" ]] || { echo "Nothing was removed."; exit 1; }
  # Everything is read again: the pause, the commit, the worker, the role, the same replacement
  # and the same set.
  (cd "$repo_root" && may_change_retained_platform "$reviewed") || exit 1
  [[ "$(verified_worker)" == "$worker" ]] || exit 1
  if ! again="$(check retire "$(collect)")" || [[ "$again" != "$plan" ]]; then
    echo "The worker's queue access changed while you confirmed. Nothing was removed." >&2
    exit 1
  fi
  done_count=0
  for id in "${remove[@]}"; do
    if ! az role assignment delete --ids "$id"; then
      check verify "$(collect)" || true
      stop "$done_count of ${#remove[@]} old grants removed; removing $id failed"
    fi
    done_count=$((done_count + 1))
  done
fi

if ! final="$(check verify "$(collect)")"; then
  stop "the worker's queue access isn't the queue worker role alone"
fi
if [[ "$final" != "$keep" ]]; then
  stop "the queue worker role assignment isn't the one relied on (${final:-none})"
fi
echo "Only the queue worker role reaches $queue. Set TF_VAR_message_processor_retired=true in"
echo "TERRAFORM_SETTINGS, re-enable the workflows, deploy, then run the hosted checks."
