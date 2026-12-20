#!/usr/bin/env bash
# Tests the owner's two changes on the retained platform end to end, offline:
# scripts/bootstrap.sh --retained and scripts/retire-queue-grants.sh. A throwaway checkout of the
# scripts stands in for the reviewed commit, and az, gh, terraform and uv are stubs.
#
# terraform writes PLAN_ID into the saved plan it is asked for and applies whatever that file
# holds; PLAN_FIXTURE is what 'terraform show -json' reports. The az stub serves the worker's
# evidence from a fixture directory per read: BEFORE first, CONFIRMED (default BEFORE) after the
# owner confirms, AFTER from then on. Every apply and every delete is logged, so a refusal can be
# shown to have changed nothing.
# Usage: bash scripts/tests/retained-changes-test.sh
set -uo pipefail

repo_root="$(cd "$(dirname "${BASH_SOURCE[0]}")/../.." && pwd)"
failures=0
work="$(mktemp -d)"
trap 'exec 7>&- 8>&- 2>/dev/null; [[ -n "${KEEP:-}" ]] || rm -rf "$work"' EXIT

# The first interpreter that runs (on Windows, python3 may be a store shortcut that doesn't).
python_bin=""
for candidate in python3 python; do
  if "$candidate" -c "" >/dev/null 2>&1; then python_bin="$(command -v "$candidate")"; break; fi
done
[[ -n "$python_bin" ]] || { echo "No Python found"; exit 1; }

stubs="$work/stubs" checkout="$work/checkout" fixtures="$work/fixtures"
stack="$checkout/infra/deployments/bootstrap"
mkdir -p "$stubs" "$stack" "$fixtures"
cp -R "$repo_root/scripts" "$checkout/scripts"
cp "$repo_root/.gitignore" "$checkout/.gitignore"
echo '# reviewed' > "$stack/main.tf"
git -C "$checkout" init -q && git -C "$checkout" config core.autocrlf false &&
  git -C "$checkout" add -A && git -C "$checkout" -c user.name=t -c user.email=t@example.com commit -qm reviewed
reviewed="$(git -C "$checkout" rev-parse HEAD)"

WORKER=00000000-0000-0000-0000-0000000000e2
OTHER=00000000-0000-0000-0000-0000000000e3
ACCOUNT=/subscriptions/s1/resourceGroups/rg-spa-dev-uks/providers/Microsoft.Storage/storageAccounts/stspadev

cat > "$stubs/az" <<'STUB'
#!/usr/bin/env bash
# The fixture for this read: each role definition read starts a new read of the evidence.
evidence() {
  local phase
  phase="$(cat "$PHASE_FILE" 2>/dev/null || echo 0)"
  case "$phase" in
    1) echo "$BEFORE" ;;
    2) echo "${CONFIRMED:-$BEFORE}" ;;
    *) echo "$AFTER" ;;
  esac
}
case "$*" in
  "account show "*) printf '%s\r\n' "s1" ;;
  "identity show "*) printf '%s\r\n' "${AZ_WORKER:-00000000-0000-0000-0000-0000000000e2}" ;;
  "storage account list "*) printf '%s\r\n' "$ACCOUNT" ;;
  "role definition list "*)
    echo $(( $(cat "$PHASE_FILE" 2>/dev/null || echo 0) + 1 )) > "$PHASE_FILE"
    cat "$(evidence)/role.json" ;;
  "role assignment list --assignee "*) cat "$(evidence)/direct.json" ;;
  "role assignment list --scope "*) cat "$(evidence)/effective.json" ;;
  "rest "*) [[ -n "${AZ_GROUPS_FAIL:-}" ]] && exit 1; cat "$(evidence)/groups.json" ;;
  "role assignment delete --ids "*)
    echo "az delete $5" >> "$TF_LOG"
    [[ -n "${AZ_DELETE_FAIL:-}" && "$5" == *"$AZ_DELETE_FAIL"* ]] && exit 1 ;;
esac
exit 0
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
case "$1" in
  init) mkdir -p .terraform ;;
  plan) for arg; do [[ "$arg" == -out=* ]] && echo "${PLAN_ID:-A}" > "${arg#-out=}"; done ;;
  show) [[ -s "${*: -1}" ]] || exit 1; cat "$PLAN_FIXTURE" ;;
  apply) echo "applied $(cat "${*: -1}")" >> "$TF_LOG" ;;
esac
exit 0
STUB
cat > "$stubs/uv" <<STUB
#!/usr/bin/env bash
while [[ \$# -gt 0 && "\$1" != python ]]; do shift; done
shift
exec "$python_bin" "\$@"
STUB
chmod +x "$stubs"/*

# Fixtures: bootstrap plans, and the worker's queue evidence as Azure would list it.
MSYS2_ARG_CONV_EXCL="/subscriptions/" "$python_bin" - "$fixtures" "$ACCOUNT" <<'PY'
import json, sys
from pathlib import Path

out, account = Path(sys.argv[1]), sys.argv[2]
worker, other, group_id = "00000000-0000-0000-0000-0000000000e2", "00000000-0000-0000-0000-0000000000e3", "00000000-0000-0000-0000-0000000000f9"
window = "/subscriptions/s1/resourceGroups/rg-spa-dev-uks"

def plan(name, window_id=window, principal=worker, actions=("create",), extra=()):
    grants = [{"address": f'module.bootstrap.azurerm_role_assignment.worker_ledger["{s}"]',
               "change": {"actions": list(actions), "after": {"principal_id": principal}}} for s in ("table", "snapshots")]
    changes = [{"address": "module.bootstrap.azurerm_role_definition.queue_worker", "change": {"actions": ["create"]}},
               *grants, *extra]
    state = {"values": {"root_module": {"child_modules": [{"resources": [
        {"address": "module.bootstrap.azurerm_resource_group.window", "values": {"id": window_id}}]}]}}}
    (out / f"{name}.json").write_text(json.dumps({"prior_state": state, "resource_changes": changes}))

plan("good")
plan("other-target", window_id="/subscriptions/s2/resourceGroups/rg-spa-dev-uks")
plan("deleting", extra=[{"address": "module.bootstrap.module.state.azurerm_storage_account.this", "change": {"actions": ["delete"]}}])
plan("wrong-recipient", principal=other)
plan("repeat", actions=("no-op",))

queue = f"{account}/queueServices/default/queues/spa-work"
definitions = "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/"
role_guid = "fe6abb15-63df-5d37-9d98-dfdba6100c23"
q = "Microsoft.Storage/storageAccounts/queueServices/queues"

def grant(name, role, scope=queue, who=worker):
    return {"id": f"{scope}/providers/Microsoft.Authorization/roleAssignments/{name}", "principalId": who,
            "roleDefinitionId": definitions + role, "scope": scope, "condition": None,
            "createdOn": "2026-01-01T00:00:00+00:00"}

def role(data_actions=(f"{q}/messages/read", f"{q}/messages/write", f"{q}/messages/process/action")):
    return [{"name": role_guid, "permissions": [{"actions": [f"{q}/read"], "dataActions": list(data_actions),
                                                 "notActions": [], "notDataActions": []}]}]

scoped = grant("scoped", role_guid)
old = {"processor": grant("processor", "8a0f0c08-91a1-4084-bc3d-661d67233fed"),
       "hand-reader": grant("hand-reader", "19e7f393-937e-4f77-808e-94535e297925"),
       "hand-contributor": grant("hand-contributor", "974c5e8b-45b9-4653-ba55-5f855dd0fb88")}
poison = grant("poison-sender", "c6a89b2d-59bc-44d0-9896-0f6e12d7b80a", f"{account}/queueServices/default/queues/spa-poison")

# The queue's listing follows the worker's unless a case sets it on its own (effective=...).
def evidence(name, direct, extra_effective=(), groups=(), role_value=None, effective=None, group_listing=None):
    d = out / name
    d.mkdir()
    on_queue = [a for a in direct if a["scope"] == queue]
    (d / "role.json").write_text(json.dumps(role_value or role()))
    (d / "direct.json").write_text(json.dumps(direct))
    (d / "effective.json").write_text(json.dumps([*on_queue, *extra_effective] if effective is None else effective))
    (d / "groups.json").write_text(json.dumps(group_listing or {"value": [{"id": g} for g in groups]}))

evidence("staged", [scoped, *old.values(), poison])
evidence("final", [scoped, poison])
evidence("unstaged", [*old.values(), poison])
evidence("partial", [scoped, old["processor"], old["hand-reader"], poison])
evidence("bad-role", [scoped, *old.values(), poison], role_value=role((f"{q}/messages/read",)))
evidence("group", [scoped, *old.values(), poison],
         [grant("group-contributor", "974c5e8b-45b9-4653-ba55-5f855dd0fb88", queue, group_id)], [group_id])
# Contradictory listings: the replacement lost from the worker's listing only, or limited by a
# condition in one listing only.
evidence("lost-for-worker", [*old.values(), poison], effective=[scoped, *old.values()])
evidence("conditioned-for-worker", [scoped | {"condition": "@Resource[x] StringEquals 'y'"}, *old.values(), poison],
         effective=[scoped, *old.values()])
# Another valid, ready replacement in place of the one relied on, in both listings.
replaced = grant("scoped-2", role_guid)
evidence("replaced", [replaced, *old.values(), poison])
evidence("final-replaced", [replaced, poison])
# The worker's listing has lost the replacement the queue's still shows.
evidence("final-lost-for-worker", [poison], effective=[scoped])
evidence("unidentified-group", [scoped, *old.values(), poison],
         [grant("group-contributor", "974c5e8b-45b9-4653-ba55-5f855dd0fb88", queue, group_id)],
         group_listing={"value": [{}]})
PY

# Runs a script in the checkout with a clean environment; stdin is the answer to its prompt.
# Usage: run_case <script and its first argument> <answer> <commit> [VAR=value...]
run_case() {
  local script="$1" answer="$2" commit="$3"
  shift 3
  : > "$work/tf.log"
  rm -f "$work/phase"
  (
    cd "$checkout" || exit 99
    # shellcheck disable=SC2086
    env -i PATH="$stubs:$PATH" HOME="$work" TF_LOG="$work/tf.log" PHASE_FILE="$work/phase" ACCOUNT="$ACCOUNT" \
      PLAN_FIXTURE="$fixtures/good.json" BEFORE="$fixtures/staged" AFTER="$fixtures/final" \
      ARM_SUBSCRIPTION_ID=s1 ARM_TENANT_ID=t1 TF_VAR_github_repository=owner/repo TF_VAR_github_owner_id=1 \
      TF_VAR_github_repository_id=2 TF_VAR_alert_email=a@example.com TF_VAR_monthly_budget=25 \
      TF_VAR_operator_object_id=00000000-0000-0000-0000-000000000003 SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks \
      TF_STATE_RESOURCE_GROUP=rg TF_STATE_STORAGE_ACCOUNT=st TF_STATE_CONTAINER=tfstate \
      TF_VAR_ledger_worker_principal_id="$WORKER" "$@" \
      bash $script "$commit" <<< "$answer"
  ) > "$work/out.log" 2>&1
}

fail() {
  echo "FAIL $1"
  sed 's/^/     /' "$work/out.log"
  failures=$((failures + 1))
}

# Usage: expect <exit> <changed: yes|no> <message it prints> <description> <run_case arguments...>
expect() {
  local want_exit="$1" want_change="$2" want_message="$3" description="$4"
  shift 4
  run_case "$@"
  local got=$? changed=no
  grep -qE '^(applied|az delete)' "$work/tf.log" && changed=yes
  if [[ "$got" == "$want_exit" && "$changed" == "$want_change" ]] && grep -qF -- "$want_message" "$work/out.log"; then
    echo "ok   $description"
  else
    fail "$description: exit $got (want $want_exit), changed $changed (want $want_change), wanted '$want_message'"
  fi
}

# --- bootstrap.sh --retained ---------------------------------------------------------------------

bootstrap="scripts/bootstrap.sh --retained"
expect 0 yes "The plan holds" "the reviewed change applies while the platform is retained" "$bootstrap" apply "$reviewed"
grep -qx "applied A" "$work/tf.log" || fail "the apply isn't this run's saved plan"
compgen -G "$stack/.terraform/retained.*" > /dev/null && fail "the run left its saved plan behind"
expect 0 yes "The plan holds"               "a repeat checks the unchanged worker grants" "$bootstrap" apply "$reviewed" PLAN_FIXTURE="$fixtures/repeat.json"
expect 1 no "isn't the bootstrap of"        "another target is refused"           "$bootstrap" apply "$reviewed" PLAN_FIXTURE="$fixtures/other-target.json"
expect 1 no "may not delete"                "an unexpected delete is refused"     "$bootstrap" apply "$reviewed" PLAN_FIXTURE="$fixtures/deleting.json"
expect 1 no "isn't granted to the verified worker" "a wrong planned recipient is refused" "$bootstrap" apply "$reviewed" PLAN_FIXTURE="$fixtures/wrong-recipient.json"
expect 1 no "not the verified worker"       "a stale exported worker is refused"  "$bootstrap" apply "$reviewed" TF_VAR_ledger_worker_principal_id="$OTHER"
grep -q '^terraform plan' "$work/tf.log" && fail "a stale worker still planned"
expect 1 no "must be set"                   "a missing worker is refused"         "$bootstrap" apply "$reviewed" TF_VAR_ledger_worker_principal_id=
expect 1 no "hosted-run.yml is active"      "a busy workflow is refused"          "$bootstrap" apply "$reviewed" GH_ACTIVE=hosted-run.yml
expect 1 no "ledger-snapshot.yml is active" "the snapshot job must be paused too" "$bootstrap" apply "$reviewed" GH_ACTIVE=ledger-snapshot.yml
expect 1 no "not the reviewed"              "another commit is refused"           "$bootstrap" apply "${reviewed//?/0}"
expect 1 no "Nothing was changed."          "nothing applies without 'apply'"     "$bootstrap" no "$reviewed"
expect 1 no "changes an existing bootstrap" "a first run is never retained"       "$bootstrap" apply "$reviewed" TF_STATE_STORAGE_ACCOUNT=

# Two overlapping runs, each waiting at its prompt: each applies or cancels only its own plan.
overlap() {
  local id="$1"
  : > "$work/$id.tf.log"
  (
    cd "$checkout" || exit 99
    env -i PATH="$stubs:$PATH" HOME="$work" TF_LOG="$work/$id.tf.log" PLAN_ID="$id" \
      PLAN_FIXTURE="$fixtures/good.json" ARM_SUBSCRIPTION_ID=s1 ARM_TENANT_ID=t1 \
      TF_VAR_github_repository=owner/repo TF_VAR_github_owner_id=1 TF_VAR_github_repository_id=2 \
      TF_VAR_alert_email=a@example.com TF_VAR_monthly_budget=25 \
      TF_VAR_operator_object_id=00000000-0000-0000-0000-000000000003 SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks \
      TF_STATE_RESOURCE_GROUP=rg TF_STATE_STORAGE_ACCOUNT=st TF_STATE_CONTAINER=tfstate \
      TF_VAR_ledger_worker_principal_id="$WORKER" bash scripts/bootstrap.sh --retained "$reviewed"
  ) < "$work/$id.in" > "$work/$id.out" 2>&1
}
# Waits (bounded) until a run's plan has passed its check, just before the prompt (read -p shows
# no prompt without a terminal).
at_prompt() {
  local tries=0
  until grep -q "The plan holds" "$work/$1.out" 2>/dev/null; do
    (( tries++ < 300 )) || return 1
    sleep 0.1
  done
}
mkfifo "$work/A.in" "$work/B.in"
exec 7<> "$work/A.in" 8<> "$work/B.in"
overlap A & a_pid=$!
at_prompt A || fail "run A never reached its prompt"
overlap B & b_pid=$!
at_prompt B || fail "run B never reached its prompt"
[[ "$(compgen -G "$stack/.terraform/retained.*" | wc -l)" -eq 2 ]] || fail "the two runs don't hold separate plans"
echo apply >&7
wait "$a_pid"; a_exit=$?
plans_left="$(cat "$stack"/.terraform/retained.*/tfplan 2>/dev/null)"
echo no >&8
wait "$b_pid"; b_exit=$?
if [[ "$a_exit" == 0 && "$(grep '^applied' "$work/A.tf.log")" == "applied A" && "$plans_left" == "B" &&
      "$b_exit" == 1 ]] && ! grep -q '^applied' "$work/B.tf.log" && ! compgen -G "$stack/.terraform/retained.*" > /dev/null; then
  echo "ok   overlapping runs apply only their own plan, and a cancel leaves the other's intact"
else
  echo "FAIL overlapping runs: A exit $a_exit ($(grep '^applied' "$work/A.tf.log")), B exit $b_exit, left '$plans_left'"
  failures=$((failures + 1))
fi

# --- retire-queue-grants.sh ----------------------------------------------------------------------

retire="scripts/retire-queue-grants.sh"
expect 0 yes "Only the queue worker role reaches" "the transition removes the three old grants" "$retire" remove "$reviewed"
removed="$(grep -oE '^az delete .*roleAssignments/[a-z-]+' "$work/tf.log" | sed 's|.*/||' | tr '\n' ' ')"
[[ "$removed" == "hand-contributor hand-reader processor " ]] || fail "the transition removed '$removed'"
grep -q $'\r' "$work/tf.log" && fail "an ID reached az with a carriage return"
expect 0 no "Only the queue worker role reaches" "a repeat finds nothing left to remove" "$retire" remove "$reviewed" BEFORE="$fixtures/final"
expect 1 no "changed while you confirmed" "the replacement lost during confirmation" "$retire" remove "$reviewed" CONFIRMED="$fixtures/unstaged"
expect 1 no "changed while you confirmed" "the role changed during confirmation"     "$retire" remove "$reviewed" CONFIRMED="$fixtures/bad-role"
expect 1 no "changed while you confirmed" "the removal set changed during confirmation" "$retire" remove "$reviewed" CONFIRMED="$fixtures/partial"
expect 1 no "changed while you confirmed" "the replacement lost from one listing during confirmation" "$retire" remove "$reviewed" CONFIRMED="$fixtures/lost-for-worker"
expect 1 no "changed while you confirmed" "a condition in one listing during confirmation" "$retire" remove "$reviewed" CONFIRMED="$fixtures/conditioned-for-worker"
expect 1 no "changed while you confirmed" "another replacement during confirmation"  "$retire" remove "$reviewed" CONFIRMED="$fixtures/replaced"
expect 1 no "only one listing has"          "the listings disagree about the replacement" "$retire" remove "$reviewed" BEFORE="$fixtures/lost-for-worker"
expect 1 no "listings disagree about"       "the listings disagree about its condition" "$retire" remove "$reviewed" BEFORE="$fixtures/conditioned-for-worker"
expect 1 no "unverified"                    "a membership without a group ID stops it" "$retire" remove "$reviewed" BEFORE="$fixtures/unidentified-group"
expect 1 yes "Stop: the worker's queue access" "a final read the listings disagree on stops it" "$retire" remove "$reviewed" AFTER="$fixtures/final-lost-for-worker"
expect 1 yes "isn't the one relied on"      "another replacement at the end stops it"  "$retire" remove "$reviewed" AFTER="$fixtures/final-replaced"
expect 1 no "isn't the one relied on"       "a repeat checks the replacement it read"  "$retire" remove "$reviewed" BEFORE="$fixtures/final" CONFIRMED="$fixtures/final-replaced"
expect 1 no "permissions aren't the reviewed ones" "a changed role is refused"        "$retire" remove "$reviewed" BEFORE="$fixtures/bad-role"
expect 1 no "isn't assigned exactly once"   "nothing goes before the scoped role"     "$retire" remove "$reviewed" BEFORE="$fixtures/unstaged"
expect 1 no "unexpected grant"              "a group's Contributor stops the transition" "$retire" remove "$reviewed" BEFORE="$fixtures/group"
expect 1 no "unverified"                    "unreadable group memberships stop it"    "$retire" remove "$reviewed" AZ_GROUPS_FAIL=1
expect 1 no "unverified"                    "another identity's owner check doesn't count" "$retire" remove "$reviewed" AZ_GROUPS_FAIL=1 SPA_OWNER_VERIFIED_NO_GROUPS="$OTHER"
expect 0 yes "as the owner verified in Entra" "the owner's check for this worker stands in" "$retire" remove "$reviewed" AZ_GROUPS_FAIL=1 SPA_OWNER_VERIFIED_NO_GROUPS="$WORKER"
expect 1 yes "Stop: 1 of 3 old grants removed" "a partial removal stops and reports" "$retire" remove "$reviewed" AZ_DELETE_FAIL=hand-reader AFTER="$fixtures/partial"
grep -qi "contributor on" "$work/out.log" && fail "a stop recommends a broad grant"
expect 0 yes "Only the queue worker role reaches" "the repeat after a partial removal finishes it" "$retire" remove "$reviewed" BEFORE="$fixtures/partial"
removed="$(grep -oE '^az delete .*roleAssignments/[a-z-]+' "$work/tf.log" | sed 's|.*/||' | tr '\n' ' ')"
[[ "$removed" == "hand-reader processor " ]] || fail "the repeat removed '$removed'"
expect 1 yes "Stop: the worker's queue access" "access left after removal stops it" "$retire" remove "$reviewed" AFTER="$fixtures/group"
grep -qi "contributor on" "$work/out.log" && fail "a stop recommends a broad grant"
expect 1 no "not the verified worker"       "another worker is refused"               "$retire" remove "$reviewed" AZ_WORKER="$OTHER"
expect 1 no "deploy.yml is active"          "a busy workflow is refused"              "$retire" remove "$reviewed" GH_ACTIVE=deploy.yml
expect 1 no "not the reviewed"              "another commit is refused"               "$retire" remove "${reviewed//?/0}"
expect 1 no "Nothing was removed."          "nothing goes without 'remove'"           "$retire" no "$reviewed"

if (( failures )); then
  echo "$failures failure(s)"
  exit 1
fi
echo "all passed"
