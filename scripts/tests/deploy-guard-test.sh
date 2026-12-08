#!/usr/bin/env bash
# Tests scripts/lib/deploy-guard.sh: which Terraform commands may change an environment, from where.
# Azure is a stub: AZ_EXISTS is whether the window group exists, AZ_COUNT its resource count,
# AZ_FAIL makes every call fail. GitHub too: GH_STATE is every window workflow's state, GH_RUNS
# how many runs are active or waiting, GH_FAIL makes every call fail.
# Usage: bash scripts/tests/deploy-guard-test.sh
set -uo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
failures=0

stubs="$(mktemp -d)"
trap 'rm -rf "$stubs"' EXIT
cat > "$stubs/az" <<'STUB'
#!/usr/bin/env bash
[[ -n "${AZ_FAIL:-}" ]] && exit 1
case "$*" in
  "group exists "*) printf '%s\r\n' "${AZ_EXISTS:-false}" ;;
  "resource list "*) printf '%s\r\n' "${AZ_COUNT:-0}" ;;
esac
exit 0
STUB
chmod +x "$stubs/az"
cat > "$stubs/gh" <<'STUB'
#!/usr/bin/env bash
[[ -n "${GH_FAIL:-}" ]] && exit 1
case "$*" in
  *"/actions/workflows/"*) printf '%s
' "${GH_STATE:-disabled_manually}" ;;
  *"/actions/runs?"*) printf '%s
' "${GH_RUNS:-0}" ;;
esac
exit 0
STUB
chmod +x "$stubs/gh"

# The variables a GitHub Actions job with OIDC sign-in has.
actions='GITHUB_ACTIONS=true ARM_USE_OIDC=true ARM_CLIENT_ID=deploy ACTIONS_ID_TOKEN_REQUEST_URL=https://token ACTIONS_ID_TOKEN_REQUEST_TOKEN=t'
group='SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks TF_VAR_github_repository=owner/repo'

# Each case runs in a clean subshell so one case's variables can't leak into the next.
expect() {
  local want="$1" description="$2"
  shift 2
  local got
  ( unset GITHUB_ACTIONS ARM_USE_OIDC ARM_CLIENT_ID ARM_USE_CLI ACTIONS_ID_TOKEN_REQUEST_URL \
          ACTIONS_ID_TOKEN_REQUEST_TOKEN SPA_WINDOW_RESOURCE_GROUP AZ_EXISTS AZ_COUNT AZ_FAIL \n          TF_VAR_github_repository GH_STATE GH_RUNS GH_FAIL
    PATH="$stubs:$PATH"
    # shellcheck source=scripts/lib/deploy-guard.sh
    source "$repo_root/scripts/lib/deploy-guard.sh"
    eval "$*" ) >/dev/null 2>&1
  got=$?
  if [[ "$got" == "$want" ]]; then
    echo "ok   $description"
  else
    echo "FAIL $description: exit $got, expected $want"
    failures=$((failures + 1))
  fi
}

# Reads, anywhere.
expect 0 "platform plan from a workstation"          may_change_environment platform plan
expect 0 "a destroy plan"                            may_change_environment platform plan -destroy -out=destroy.tfplan
expect 0 "platform output"                           may_change_environment platform output -json
expect 0 "platform state list"                       may_change_environment platform state list

# The platform changes only in the pipeline.
expect 1 "platform apply from a workstation"         may_change_environment platform apply
expect 1 "platform destroy from a workstation"       may_change_environment platform destroy
expect 1 "platform state mv from a workstation"      may_change_environment platform state mv a b
expect 0 "platform apply in the pipeline"            "$actions may_change_environment platform apply platform.tfplan"
expect 1 "pipeline variables without an OIDC token"  "GITHUB_ACTIONS=true ARM_USE_OIDC=true ARM_CLIENT_ID=x may_change_environment platform apply"
expect 1 "-chdir before apply is a change"           may_change_environment platform -chdir=. apply
expect 1 "refresh is a change"                       may_change_environment platform refresh

# The lease is never skipped or broken, not even for a read, not even in the pipeline.
expect 1 "plan with -lock=false"                     may_change_environment platform plan -lock=false
expect 1 "apply with -lock=false in the pipeline"    "$actions may_change_environment platform apply -lock=false"
expect 1 "force-unlock in the pipeline"              "$actions may_change_environment platform force-unlock 1234"
expect 1 "state push in the pipeline"                "$actions may_change_environment platform state push x.tfstate"

# The bootstrap: the owner, between windows only.
expect 0 "bootstrap apply before the window group exists" "$group may_change_environment bootstrap apply"
expect 0 "bootstrap apply with an empty window group"     "$group AZ_EXISTS=true AZ_COUNT=0 may_change_environment bootstrap apply"
expect 1 "bootstrap apply while a window is up"           "$group AZ_EXISTS=true AZ_COUNT=7 may_change_environment bootstrap apply"
expect 1 "bootstrap apply when Azure can't be read"       "$group AZ_FAIL=1 may_change_environment bootstrap apply"
expect 1 "bootstrap apply without the window group named" may_change_environment bootstrap apply
expect 1 "bootstrap apply from the pipeline"              "$actions $group may_change_environment bootstrap apply"
expect 0 "bootstrap plan while a window is up"            "$group AZ_EXISTS=true AZ_COUNT=7 may_change_environment bootstrap plan"

# ... and only while every window workflow is disabled and no run is active or waiting.
expect 1 "bootstrap apply with a window workflow enabled" "$group GH_STATE=active may_change_environment bootstrap apply"
expect 1 "bootstrap apply with a run waiting"             "$group GH_RUNS=1 may_change_environment bootstrap apply"
expect 1 "bootstrap apply when GitHub can't be read"      "$group GH_FAIL=1 may_change_environment bootstrap apply"
expect 1 "bootstrap apply without the repository named"   "SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks may_change_environment bootstrap apply"

if (( failures )); then
  echo "$failures failure(s)"
  exit 1
fi
echo "all passed"
