#!/usr/bin/env bash
# The owner's setup, run from a workstation: state storage, the checkpoint account,
# the stable window resource group and the GitHub workflow identities with their rights. The
# first run starts with local state, then moves it into the account it has just created; later
# runs use that remote state. It refuses while a window is up (scripts/lib/deploy-guard.sh).
#
# --retained applies one reviewed change while the platform is retained: from the reviewed
# commit, with every operation workflow paused, for the worker verified in Azure, as this run's
# own saved plan that plan_guard.py allows for it (the ledger, its grants to that worker and
# the queue role; nothing deleted, replaced or forgotten).
#
# Usage: scripts/bootstrap.sh          (reads configuration from .env in the repository root)
#        scripts/bootstrap.sh --retained <reviewed commit SHA>
set -euo pipefail

retained=""
if [[ "${1:-}" == "--retained" ]]; then
  retained="${2:-}"
  [[ -n "$retained" ]] || { echo "Usage: scripts/bootstrap.sh --retained <reviewed commit SHA>" >&2; exit 1; }
elif (( $# )); then
  echo "Usage: scripts/bootstrap.sh [--retained <reviewed commit SHA>]" >&2
  exit 1
fi

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
stack_dir="$repo_root/infra/deployments/bootstrap"
env_file="$repo_root/.env"
state_key="bootstrap.tfstate"

# .env fills in configuration; anything already set in the environment wins.
if [[ -f "$env_file" ]]; then
  preset_env="$(export -p | grep -v '^declare -[a-z]*r')"
  set -a
  # shellcheck disable=SC1090
  source "$env_file"
  set +a
  eval "$preset_env"
fi

# Empty TF_VAR_* lines would reach Terraform as empty strings; unset them so defaults apply.
while IFS='=' read -r name _; do
  if [[ -z "${!name}" ]]; then unset "$name"; fi
done < <(env | grep '^TF_VAR_' || true)

# Git Bash on Windows rewrites values starting with "/" into Windows paths for native programs.
export MSYS2_ENV_CONV_EXCL="${MSYS2_ENV_CONV_EXCL:+$MSYS2_ENV_CONV_EXCL;}TF_VAR_"

required=(ARM_SUBSCRIPTION_ID ARM_TENANT_ID TF_VAR_github_repository TF_VAR_github_owner_id
          TF_VAR_github_repository_id TF_VAR_alert_email TF_VAR_monthly_budget SPA_WINDOW_RESOURCE_GROUP)
missing=()
for name in "${required[@]}"; do
  [[ -n "${!name:-}" ]] || missing+=("$name")
done
if (( ${#missing[@]} )); then
  echo "Missing configuration: ${missing[*]}. Copy .env.example to .env and fill it in." >&2
  exit 1
fi

# The Azure CLI session must match the configured subscription before anything changes.
current_subscription="$(az account show --query id -o tsv)"
if [[ "${current_subscription%$'\r'}" != "$ARM_SUBSCRIPTION_ID" ]]; then
  echo "Azure CLI is signed in to $current_subscription, but ARM_SUBSCRIPTION_ID is $ARM_SUBSCRIPTION_ID." >&2
  echo "Run: az account set --subscription $ARM_SUBSCRIPTION_ID" >&2
  exit 1
fi

# shellcheck source=scripts/lib/deploy-guard.sh
source "$repo_root/scripts/lib/deploy-guard.sh"
if [[ -n "$retained" ]]; then
  (cd "$repo_root" && may_change_retained_platform "$retained") || exit 1
else
  may_change_environment bootstrap apply || exit 1
fi

# A federated credential with the wrong subject is created without error and only fails when a
# workflow signs in, so check the subject prefix GitHub actually issues.
expected_prefix="repo:${TF_VAR_github_repository%%/*}@${TF_VAR_github_owner_id}/${TF_VAR_github_repository#*/}@${TF_VAR_github_repository_id}"
check_oidc_subject() {
  local repo="$TF_VAR_github_repository" actual_prefix settings use_default use_immutable reported_prefix
  actual_prefix="$(gh api "repos/$repo" --jq '"repo:\(.owner.login)@\(.owner.id)/\(.name)@\(.id)"' 2>/dev/null)" || return 2
  if [[ "$actual_prefix" != "$expected_prefix" ]]; then
    echo "The repository gives the OIDC prefix '$actual_prefix', but the configuration would trust" >&2
    echo "'$expected_prefix'. Check TF_VAR_github_* in .env." >&2
    return 1
  fi
  settings="$(gh api "repos/$repo/actions/oidc/customization/sub" --jq '[
      (.use_default | tostring),
      (if has("use_immutable_subject") then (.use_immutable_subject | tostring) else "" end),
      (.sub_claim_prefix // "")
    ] | join("|")' 2>/dev/null)" || return 2
  IFS='|' read -r use_default use_immutable reported_prefix <<< "$settings"
  if [[ "$use_default" != "true" ]]; then
    echo "The repository uses a customised OIDC subject template; the credentials expect GitHub's default." >&2
    return 1
  fi
  if [[ "$use_immutable" == "false" ]] || [[ -n "$reported_prefix" && "$reported_prefix" != "$expected_prefix" ]]; then
    echo "GitHub issues subjects starting with '${reported_prefix:-repo:$repo}', not '$expected_prefix'." >&2
    echo "Opt the repository in to immutable subjects first." >&2
    return 1
  fi
  echo "OIDC subject prefix matches the repository: $expected_prefix"
}
check_oidc_subject && status=0 || status=$?
if (( status == 1 )); then
  exit 1
elif (( status == 2 )); then
  echo "Couldn't read the OIDC settings from GitHub (is gh signed in?). Nothing was changed." >&2
  exit 1
fi

# shellcheck source=scripts/lib/env-file.sh
source "$repo_root/scripts/lib/env-file.sh"

backend_args() {
  echo "-backend-config=resource_group_name=$TF_STATE_RESOURCE_GROUP" \
       "-backend-config=storage_account_name=$TF_STATE_STORAGE_ACCOUNT" \
       "-backend-config=container_name=$TF_STATE_CONTAINER" \
       "-backend-config=key=$state_key"
}

# The operator is recorded once, so a later plan by someone else sees the same desired state.
if [[ -z "${TF_VAR_operator_object_id:-}" ]]; then
  TF_VAR_operator_object_id="$(az ad signed-in-user show --query id -o tsv)"
  TF_VAR_operator_object_id="${TF_VAR_operator_object_id%$'\r'}"
  export TF_VAR_operator_object_id
  set_env_value "$env_file" TF_VAR_operator_object_id "$TF_VAR_operator_object_id"
  echo "Recorded the operator in .env."
fi

cd "$stack_dir"

if [[ -n "$retained" ]]; then
  if [[ -z "${TF_STATE_STORAGE_ACCOUNT:-}" || -s terraform.tfstate ]]; then
    echo "--retained changes an existing bootstrap: .env must name its state storage, with no local" >&2
    echo "state. Nothing was changed." >&2
    exit 1
  fi
  # The retained worker, read from Azure, must be the one the owner verified; the plan's worker
  # grants are then checked against it.
  worker="$(verified_worker)" || exit 1
  # Each run's saved plan is its own: a private directory under the ignored .terraform/, by a
  # relative path (Git Bash would rewrite an absolute one), removed only by this run.
  # shellcheck disable=SC2046
  terraform init -input=false -reconfigure $(backend_args)
  plan_dir="$(mktemp -d .terraform/retained.XXXXXXXX)"
  trap 'rm -rf "$stack_dir/$plan_dir"' EXIT
  terraform plan -input=false -out="$plan_dir/tfplan"
  terraform show -json "$plan_dir/tfplan" > "$plan_dir/plan.json"
  window_id="/subscriptions/$ARM_SUBSCRIPTION_ID/resourceGroups/$SPA_WINDOW_RESOURCE_GROUP"
  # Git Bash would rewrite the group ID, which starts with "/", into a Windows path.
  guard="$repo_root/scripts/window/plan_guard.py"
  if ! MSYS2_ARG_CONV_EXCL="/subscriptions/" uv run --no-sync --project "$repo_root" python \
         "$guard" "$plan_dir/plan.json" --retained-bootstrap "$window_id" "$worker"; then
    echo "The plan isn't the reviewed retained change. Nothing was changed." >&2
    exit 1
  fi
  read -r -p "Apply exactly this plan to $window_id's bootstrap? Type 'apply': " answer
  [[ "$answer" == "apply" ]] || { echo "Nothing was changed."; exit 1; }
  # Nothing may have started, the checkout may not have moved and the worker may not have
  # changed while the plan was read.
  (cd "$repo_root" && may_change_retained_platform "$retained") || exit 1
  [[ "$(verified_worker)" == "$worker" ]] || exit 1
  terraform apply -input=false "$plan_dir/tfplan"
  exit 0
fi

if [[ -n "${TF_STATE_STORAGE_ACCOUNT:-}" ]]; then
  if [[ -s terraform.tfstate ]]; then
    echo "Found bootstrap state on this machine ($stack_dir/terraform.tfstate) while .env names state" >&2
    echo "storage $TF_STATE_STORAGE_ACCOUNT. Resolve which is current before running again. Nothing was changed." >&2
    exit 1
  fi
  echo "State storage exists ($TF_STATE_STORAGE_ACCOUNT); applying against remote state."
  # shellcheck disable=SC2046
  terraform init -input=false -reconfigure $(backend_args)
  terraform apply
  exit 0
fi

if [[ -s terraform.tfstate ]]; then
  echo "Resuming: bootstrap state from an earlier run is still on this machine; moving it into Azure."
else
  # With no state anywhere, an existing bootstrap would be created a second time.
  bootstrap_group="rg-${TF_VAR_name_prefix:-spa}-bootstrap-${TF_VAR_location_short:-uks}"
  if ! exists="$(az group exists --name "$bootstrap_group")"; then
    echo "Couldn't check whether $bootstrap_group exists. Nothing was changed." >&2
    exit 1
  fi
  if [[ "${exists//[[:space:]]/}" != "false" ]]; then
    echo "$bootstrap_group exists, but .env names no state storage and there's no local state to resume" >&2
    echo "from. Put its TF_STATE_* values in .env. Nothing was changed." >&2
    exit 1
  fi
  echo "First run: creating state storage with local state."
fi
cat > backend_override.tf <<'EOF'
# Temporary, written by scripts/bootstrap.sh for the first run only.
terraform {
  backend "local" {}
}
EOF
trap 'rm -f "$stack_dir/backend_override.tf"' EXIT

terraform init -input=false -reconfigure
terraform apply

TF_STATE_RESOURCE_GROUP="$(terraform output -raw state_resource_group_name)"
TF_STATE_STORAGE_ACCOUNT="$(terraform output -raw state_storage_account_name)"
TF_STATE_CONTAINER="$(terraform output -raw state_container_name)"

rm -f backend_override.tf
echo "Moving bootstrap state into $TF_STATE_STORAGE_ACCOUNT/$TF_STATE_CONTAINER/$state_key."

# A new role assignment can take a few minutes to take effect, so retry the migration.
for attempt in {1..10}; do
  # shellcheck disable=SC2046
  if terraform init -input=false -migrate-state -force-copy $(backend_args); then
    break
  fi
  if (( attempt == 10 )); then
    echo "State migration failed. Local state is kept in $stack_dir/terraform.tfstate; rerun to resume." >&2
    exit 1
  fi
  echo "Storage access not active yet; retrying in 30 seconds (attempt $attempt of 10)."
  sleep 30
done

# Recorded only now: from here on, runs use the remote state.
set_env_value "$env_file" TF_STATE_RESOURCE_GROUP "$TF_STATE_RESOURCE_GROUP"
set_env_value "$env_file" TF_STATE_STORAGE_ACCOUNT "$TF_STATE_STORAGE_ACCOUNT"
set_env_value "$env_file" TF_STATE_CONTAINER "$TF_STATE_CONTAINER"

rm -f terraform.tfstate terraform.tfstate.backup
echo
echo "Bootstrap complete. Values for the GitHub configuration:"
terraform output
