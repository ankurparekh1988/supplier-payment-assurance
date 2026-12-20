#!/usr/bin/env bash
# Where Terraform may change an environment from.
#
# - Reads run anywhere.
# - The platform changes only in the deployment pipeline, signed in with GitHub's OIDC token,
#   after the environment's approval.
# - The bootstrap is the owner's, from a workstation, and only while the window's resource
#   group holds no resources and every window workflow is disabled with nothing running.
# - The exceptions are the owner's reviewed changes while the platform is retained
#   (scripts/bootstrap.sh --retained, scripts/retire-queue-grants.sh): the same pause, at the
#   reviewed commit, and only the exact changes each one checks for.
# - Nothing ever skips or breaks the state lease.
#
# This guards against mistakes, not against an Owner determined to bypass it: Azure RBAC is
# the boundary. Anything it can't confirm, it refuses.

# Succeeds when the arguments would skip or break the state lease.
bypasses_lock() {
  [[ "${1:-}" == "force-unlock" ]] && return 0
  [[ "${1:-}" == "state" && "${2:-}" == "push" ]] && return 0
  local arg
  for arg in "$@"; do
    case "$arg" in
      -lock=false | -lock=0 | -lock=f | -lock=F | -lock=FALSE | -lock=False) return 0 ;;
    esac
  done
  return 1
}

# Succeeds for Terraform commands that only read. Everything else counts as a change, including
# commands not listed here and global options such as -chdir placed before the command.
reads_only() {
  case "${1:-}" in
    plan | show | output | validate | providers | version) return 0 ;;
    state) [[ "${2:-}" =~ ^(list|show|pull)$ ]] ;;
    *) return 1 ;;
  esac
}

# Succeeds inside a GitHub Actions job that signs in with GitHub's OIDC token, and holds
# Terraform to that credential: with the CLI fallback off, these variables set on a
# workstation get no token.
in_pipeline() {
  [[ "${GITHUB_ACTIONS:-}" == "true" && "${ARM_USE_OIDC:-}" == "true" && -n "${ARM_CLIENT_ID:-}" &&
     -n "${ACTIONS_ID_TOKEN_REQUEST_URL:-}" && -n "${ACTIONS_ID_TOKEN_REQUEST_TOKEN:-}" ]] || return 1
  export ARM_USE_CLI=false
}

# Succeeds when the window's resource group holds no resources (or doesn't exist yet), read
# from Azure. A bootstrap change while a window is up could cut its identities' rights.
window_group_empty() {
  local group="${SPA_WINDOW_RESOURCE_GROUP:-}" exists count
  if [[ -z "$group" ]]; then
    echo "SPA_WINDOW_RESOURCE_GROUP isn't set, so the window can't be confirmed closed. Nothing was changed." >&2
    return 1
  fi
  if ! exists="$(az group exists --name "$group" 2>/dev/null)"; then
    echo "Couldn't check whether $group exists. Nothing was changed." >&2
    return 1
  fi
  exists="${exists//[[:space:]]/}"
  [[ "$exists" == "false" ]] && return 0
  if [[ "$exists" != "true" ]] ||
     ! count="$(az resource list --resource-group "$group" --query 'length(@)' -o tsv 2>/dev/null)"; then
    echo "Couldn't list the resources in $group. Nothing was changed." >&2
    return 1
  fi
  count="${count//[[:space:]]/}"
  if [[ "$count" != "0" ]]; then
    echo "$group holds $count resource(s): a window is up. Change the bootstrap only between windows." >&2
    return 1
  fi
}

# The workflows that sign in to Azure on a schedule or a dispatch.
OPERATION_WORKFLOWS=(deploy.yml teardown.yml hosted-run.yml ledger-snapshot.yml)

# Succeeds when every window workflow is disabled and no run in the repository is active or
# waiting, read from GitHub: an empty group alone doesn't stop a queued open from starting
# mid-change.
operations_paused() {
  local repo="${TF_VAR_github_repository:-}" workflow state status count
  if [[ -z "$repo" ]]; then
    echo "TF_VAR_github_repository isn't set, so the workflows can't be confirmed paused. Nothing was changed." >&2
    return 1
  fi
  for workflow in "${OPERATION_WORKFLOWS[@]}"; do
    if ! state="$(gh api "repos/$repo/actions/workflows/$workflow" --jq '.state' 2>/dev/null)"; then
      echo "Couldn't read $workflow from GitHub. Nothing was changed." >&2
      return 1
    fi
    state="${state//[[:space:]]/}"
    if [[ "$state" != "disabled_manually" ]]; then
      echo "$workflow is $state: disable every window workflow (gh workflow disable) first. Nothing was changed." >&2
      return 1
    fi
  done
  for status in in_progress queued waiting pending requested; do
    if ! count="$(gh api "repos/$repo/actions/runs?status=$status&per_page=1" --jq '.total_count' 2>/dev/null)"; then
      echo "Couldn't list the repository's runs. Nothing was changed." >&2
      return 1
    fi
    count="${count//[[:space:]]/}"
    if [[ "$count" != "0" ]]; then
      echo "$count run(s) $status: wait for them to finish. Nothing was changed." >&2
      return 1
    fi
  done
}

# Succeeds when 'terraform <args>' may run for the deployment from here.
# Usage: may_change_environment <deployment> <terraform arguments...>
may_change_environment() {
  local deployment="$1"
  shift
  if bypasses_lock "$@"; then
    echo "'terraform $*' would skip or break the state lease. A stuck lease stops and escalates." >&2
    return 1
  fi
  reads_only "$@" && return 0

  if [[ "$deployment" == "bootstrap" ]]; then
    # The bootstrap creates the pipeline's own identities and rights; no pipeline holds those.
    if in_pipeline; then
      echo "The bootstrap is applied by the owner, never by a pipeline. Nothing was changed." >&2
      return 1
    fi
    window_group_empty && operations_paused
    return
  fi
  in_pipeline && return 0

  echo "'terraform $*' for '$deployment' runs only in the deployment pipeline. Use 'plan' locally." >&2
  return 1
}

# Succeeds when this checkout is exactly the reviewed commit, with nothing changed or added
# under infra/ or scripts/: the plan that is checked is the reviewed code's.
# Usage: at_reviewed_commit <full commit SHA>
at_reviewed_commit() {
  local reviewed="${1:-}" head changed
  if [[ ! "$reviewed" =~ ^[0-9a-f]{40}$ ]]; then
    echo "Give the reviewed commit's full SHA. Nothing was changed." >&2
    return 1
  fi
  if ! head="$(git rev-parse HEAD 2>/dev/null)" ||
     ! changed="$(git status --porcelain --untracked-files=all -- infra scripts 2>/dev/null)"; then
    echo "Couldn't read the checkout's commit. Nothing was changed." >&2
    return 1
  fi
  if [[ "$head" != "$reviewed" ]]; then
    echo "The checkout is at $head, not the reviewed $reviewed. Nothing was changed." >&2
    return 1
  fi
  if [[ -n "$changed" ]]; then
    echo "infra/ or scripts/ differ from the reviewed commit. Nothing was changed." >&2
    return 1
  fi
}

# Succeeds when the owner may make a reviewed change while the platform is retained: from a
# workstation, at the reviewed commit, with every operation workflow disabled and nothing
# running. The change itself is checked by its own script.
# Usage: may_change_retained_platform <full commit SHA>
may_change_retained_platform() {
  if in_pipeline; then
    echo "The bootstrap is applied by the owner, never by a pipeline. Nothing was changed." >&2
    return 1
  fi
  at_reviewed_commit "${1:-}" && operations_paused
}

# Succeeds when id-<prefix>-worker in the window group, read from Azure, is the worker the owner
# verified (TF_VAR_ledger_worker_principal_id), and prints that object ID. A stale exported
# value, a missing identity or an unreadable answer is refused before anything changes.
verified_worker() {
  local expected="${TF_VAR_ledger_worker_principal_id:-}" group="${SPA_WINDOW_RESOURCE_GROUP:-}"
  local name="id-${TF_VAR_name_prefix:-spa}-worker" actual
  if [[ -z "$expected" || -z "$group" ]]; then
    echo "TF_VAR_ledger_worker_principal_id and SPA_WINDOW_RESOURCE_GROUP must be set. Nothing was changed." >&2
    return 1
  fi
  if ! actual="$(az identity show -g "$group" -n "$name" --query principalId -o tsv 2>/dev/null)"; then
    echo "Couldn't read $name in $group. Nothing was changed." >&2
    return 1
  fi
  actual="${actual//[[:space:]]/}"
  if [[ "$actual" != "$expected" ]]; then
    echo "$name in $group is '$actual', not the verified worker $expected. Nothing was changed." >&2
    return 1
  fi
  echo "$actual"
}
