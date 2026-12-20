#!/usr/bin/env bash
# Tests the owner's two changes on the retained platform end to end, offline:
# scripts/bootstrap.sh --retained and scripts/retire-queue-grants.sh. A throwaway checkout of the
# scripts stands in for the reviewed commit, and az, gh, terraform and uv are stubs.
# PLAN_FIXTURE is the plan 'terraform show -json' reports; BEFORE and AFTER are the worker's
# role assignments before and after the removal. Every terraform call and every az delete is
# logged, so a refusal can be shown to have changed nothing.
# Usage: bash scripts/tests/retained-changes-test.sh
set -uo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
failures=0
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# The first interpreter that runs (on Windows, python3 may be a store shortcut that doesn't).
python_bin=""
for candidate in python3 python; do
  if "$candidate" -c "" >/dev/null 2>&1; then python_bin="$(command -v "$candidate")"; break; fi
done
[[ -n "$python_bin" ]] || { echo "No Python found"; exit 1; }
stubs="$work/stubs" checkout="$work/checkout"
mkdir -p "$stubs" "$checkout/infra/deployments/bootstrap"
cp -R "$repo_root/scripts" "$checkout/scripts"
echo '# reviewed' > "$checkout/infra/deployments/bootstrap/main.tf"
git -C "$checkout" init -q && git -C "$checkout" config core.autocrlf false &&
  git -C "$checkout" add -A && git -C "$checkout" -c user.name=t -c user.email=t@example.com commit -qm reviewed
reviewed="$(git -C "$checkout" rev-parse HEAD)"

cat > "$stubs/az" <<'STUB'
#!/usr/bin/env bash
case "$*" in
  "account show "*) printf '%s\r\n' "s1" ;;
  "identity show "*) printf '%s\r\n' "${AZ_WORKER:-00000000-0000-0000-0000-0000000000e2}" ;;
  "storage account list "*) printf '%s\r\n' "/subscriptions/s1/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stspadev" ;;
  "role definition list "*) printf '%s\r\n' "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/6b1f5a52-1c87-5a3f-9b77-1d5a9b4b2f11" ;;
  "role assignment list "*) if grep -q '^az role assignment delete' "$TF_LOG"; then cat "$AFTER"; else cat "$BEFORE"; fi ;;
  "role assignment delete "*) echo "az $*" >> "$TF_LOG" ;;
esac
STUB
cat > "$stubs/gh" <<'STUB'
#!/usr/bin/env bash
case "$*" in
  *"/actions/workflows/${GH_ACTIVE:-none}"*) echo active ;;
  *"/actions/workflows/"*) echo disabled_manually ;;
  *"/actions/runs?"*) echo 0 ;;
  *"/oidc/customization/sub"*) echo 'true|true|' ;;
  "api repos/owner/repo "*) echo 'repo:owner@1/repo@2' ;;
esac
STUB
cat > "$stubs/terraform" <<'STUB'
#!/usr/bin/env bash
echo "terraform $*" >> "$TF_LOG"
[[ "$1" == "show" ]] && cat "$PLAN_FIXTURE"
exit 0
STUB
cat > "$stubs/uv" <<STUB
#!/usr/bin/env bash
shift 3  # run --no-sync python
exec "$python_bin" "\$@"
STUB
chmod +x "$stubs"/*

# Plans as 'terraform show -json' gives them: the window group in the prior state, and changes.
plan() {
  local window="$1" change="$2"
  cat <<JSON
{"prior_state": {"values": {"root_module": {"child_modules": [{"resources": [
  {"address": "module.bootstrap.azurerm_resource_group.window", "values": {"id": "$window"}}]}]}}},
 "resource_changes": [
  {"address": "module.bootstrap.azurerm_role_definition.queue_worker", "change": {"actions": ["create"]}},
  $change]}
JSON
}
window="/subscriptions/s1/resourceGroups/rg-spa-dev-uks"
ledger='{"address": "module.bootstrap.module.ledger.azurerm_storage_account.this", "change": {"actions": ["create"]}}'
deleting='{"address": "module.bootstrap.module.state.azurerm_storage_account.this", "change": {"actions": ["delete"]}}'
plan "$window" "$ledger" > "$work/good.json"
plan "/subscriptions/s2/resourceGroups/rg-spa-dev-uks" "$ledger" > "$work/other-target.json"
plan "$window" "$deleting" > "$work/deleting.json"

# The worker's role assignments, as 'az role assignment list' gives them.
grant() {
  local name="$1" role="$2" scope="${3:-/subscriptions/s1/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stspadev/queueServices/default/queues/spa-work}"
  printf '{"id": "%s/providers/Microsoft.Authorization/roleAssignments/%s", "principalId": "00000000-0000-0000-0000-0000000000e2", "roleDefinitionId": "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/%s", "scope": "%s"}' \
    "$scope" "$name" "$role" "$scope"
}
scoped="$(grant scoped 6b1f5a52-1c87-5a3f-9b77-1d5a9b4b2f11)"
old="$(grant processor 8a0f0c08-91a1-4084-bc3d-661d67233fed), $(grant hand-reader 19e7f393-937e-4f77-808e-94535e297925), $(grant hand-contributor 974c5e8b-45b9-4653-ba55-5f855dd0fb88)"
broad="$(grant account-contributor 974c5e8b-45b9-4653-ba55-5f855dd0fb88 /subscriptions/s1/resourceGroups/rg-spa-dev-uks)"
echo "[$scoped, $old]" > "$work/staged.json"
echo "[$scoped]" > "$work/final.json"
echo "[$scoped, $old, $broad]" > "$work/broad.json"
echo "[$old]" > "$work/unstaged.json"

# Runs the script with the given environment additions; echoes nothing, returns its exit status.
# Usage: run_case <script and its first argument> <answer> <commit> [VAR=value...]
run_case() {
  local script="$1" answer="$2" commit="$3"
  shift 3
  : > "$work/tf.log"
  (
    cd "$checkout" || exit 99
    env -i PATH="$stubs:$PATH" HOME="$work" TF_LOG="$work/tf.log" PLAN_FIXTURE="$work/good.json" \
      ARM_SUBSCRIPTION_ID=s1 ARM_TENANT_ID=t1 TF_VAR_github_repository=owner/repo TF_VAR_github_owner_id=1 \
      TF_VAR_github_repository_id=2 TF_VAR_alert_email=a@example.com TF_VAR_monthly_budget=25 \
      TF_VAR_operator_object_id=00000000-0000-0000-0000-000000000003 SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks \
      TF_STATE_RESOURCE_GROUP=rg TF_STATE_STORAGE_ACCOUNT=st TF_STATE_CONTAINER=tfstate \
      TF_VAR_ledger_worker_principal_id=00000000-0000-0000-0000-0000000000e2 \
      BEFORE="$work/staged.json" AFTER="$work/final.json" "$@" \
      bash $script "$commit" <<< "$answer"
  ) > "$work/out.log" 2>&1
}

# Usage: expect <exit> <changed: yes|no> <message it prints> <description> <run_case arguments...>
expect() {
  local want_exit="$1" want_apply="$2" want_message="$3" description="$4"
  shift 4
  run_case "$@"
  local got=$? applied=no
  grep -qE '^(terraform apply|az role assignment delete)' "$work/tf.log" && applied=yes
  if [[ "$got" == "$want_exit" && "$applied" == "$want_apply" ]] && grep -qF -- "$want_message" "$work/out.log"; then
    echo "ok   $description"
  else
    echo "FAIL $description: exit $got (want $want_exit), applied $applied (want $want_apply), wanted '$want_message'"
    sed 's/^/     /' "$work/out.log"
    failures=$((failures + 1))
  fi
}

bootstrap="scripts/bootstrap.sh --retained"
expect 0 yes "The plan holds" "the reviewed change applies while the platform is retained" "$bootstrap" apply "$reviewed"
grep -q "^terraform apply -input=false retained.tfplan$" "$work/tf.log" ||
  { echo "FAIL the apply isn't the saved plan"; failures=$((failures + 1)); }
expect 1 no "isn't the bootstrap of"        "another target is refused"           "$bootstrap" apply "$reviewed" PLAN_FIXTURE="$work/other-target.json"
expect 1 no "may not delete"                "an unexpected delete is refused"     "$bootstrap" apply "$reviewed" PLAN_FIXTURE="$work/deleting.json"
expect 1 no "hosted-run.yml is active"      "a busy workflow is refused"          "$bootstrap" apply "$reviewed" GH_ACTIVE=hosted-run.yml
expect 1 no "ledger-snapshot.yml is active" "the snapshot job must be paused too" "$bootstrap" apply "$reviewed" GH_ACTIVE=ledger-snapshot.yml
expect 1 no "not the reviewed"              "another commit is refused"           "$bootstrap" apply "${reviewed//?/0}"
expect 1 no "Nothing was changed."          "nothing applies without 'apply'"     "$bootstrap" no "$reviewed"
expect 1 no "changes an existing bootstrap" "a first run is never retained"       "$bootstrap" apply "$reviewed" TF_STATE_STORAGE_ACCOUNT=

retire="scripts/retire-queue-grants.sh"
expect 0 yes "Only the queue worker role reaches" "the transition removes the three old grants" "$retire" remove "$reviewed"
removed="$(grep '^az role assignment delete' "$work/tf.log" | grep -oE 'roleAssignments/[a-z-]+' | sort | tr '\n' ' ')"
[[ "$removed" == "roleAssignments/hand-contributor roleAssignments/hand-reader roleAssignments/processor " ]] ||
  { echo "FAIL the transition removed '$removed'"; failures=$((failures + 1)); }
expect 0 no "Only the queue worker role reaches" "a repeat finds nothing left to remove" "$retire" remove "$reviewed" BEFORE="$work/final.json"
expect 1 no "unexpected grant"              "a broader grant stops the transition" "$retire" remove "$reviewed" BEFORE="$work/broad.json"
expect 1 no "isn't granted once"            "nothing goes before the scoped role"  "$retire" remove "$reviewed" BEFORE="$work/unstaged.json"
expect 1 no "isn't the verified worker"     "another worker is refused"            "$retire" remove "$reviewed" AZ_WORKER=00000000-0000-0000-0000-0000000000e3
expect 1 no "deploy.yml is active"          "a busy workflow is refused"           "$retire" remove "$reviewed" GH_ACTIVE=deploy.yml
expect 1 no "not the reviewed"              "another commit is refused"            "$retire" remove "${reviewed//?/0}"
expect 1 no "Nothing was removed."          "nothing goes without 'remove'"        "$retire" no "$reviewed"
expect 1 yes "Stop: the old"                "a fallback left after removal fails"  "$retire" remove "$reviewed" AFTER="$work/broad.json"

if (( failures )); then
  echo "$failures failure(s)"
  exit 1
fi
echo "all passed"
