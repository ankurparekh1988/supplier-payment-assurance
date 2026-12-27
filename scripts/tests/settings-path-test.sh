#!/usr/bin/env bash
# The approval's and the agent-check subject's settings paths, offline: a TERRAFORM_SETTINGS entry goes through the literal
# export line of terraform-setup and the empty-value normalization of scripts/terraform.sh,
# then into the platform root's mock tests. Removing the key, or blanking it, leaves null.
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
deployment="$root/infra/deployments/platform"
action="$root/.github/actions/terraform-setup/action.yml"
wrapper="$root/scripts/terraform.sh"

# The exact lines, not copies: if either file changes, this test runs the new line.
export_line="$(grep -F 'jq -r '"'"'to_entries[] | "\(.key)=\(.value)"'"'"' <<< "$SETTINGS"' "$action" \
  | sed -E 's/^[[:space:]]+//; s/ >> "\$GITHUB_ENV"$//')"
[[ -n "$export_line" ]] || { echo "export line not found in $action" >&2; exit 1; }
normalize="$(sed -n '/^# Empty TF_VAR_\* lines/,/^done < <(env/p' "$wrapper")"
[[ "$normalize" == *"unset"* ]] || { echo "normalization not found in $wrapper" >&2; exit 1; }

run_case() {  # settings JSON, test directory under tests-settings
  local settings="$1" dir="$2" out
  (
    for name in $(env | sed -n 's/^\(TF_VAR_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
    SETTINGS="$settings"
    while IFS= read -r line; do
      line="${line%$'\r'}"  # jq on Windows ends lines with CRLF; GitHub's runner doesn't
      [[ -n "$line" ]] && export "${line%%=*}=${line#*=}"
    done < <(eval "$export_line")
    eval "$normalize"
    cd "$deployment"
    out="$(terraform test -no-color -test-directory="tests-settings/$dir")"
    # A test directory Terraform can't find still exits 0: require the run itself.
    grep -q "Success! 1 passed, 0 failed." <<< "$out" || { echo "$out" >&2; exit 1; }
  )
  echo "ok: $dir with $(jq -c 'keys' <<< "$settings")"
}

refused_case() {  # settings JSON that Terraform's own validation must refuse
  local settings="$1" out
  (
    for name in $(env | sed -n 's/^\(TF_VAR_[A-Za-z0-9_]*\)=.*/\1/p'); do unset "$name"; done
    SETTINGS="$settings"
    while IFS= read -r line; do
      line="${line%$'\r'}"
      [[ -n "$line" ]] && export "${line%%=*}=${line#*=}"
    done < <(eval "$export_line")
    eval "$normalize"
    cd "$deployment"
    if out="$(terraform test -no-color -test-directory=tests-settings/unset 2>&1)"; then
      echo "accepted: $settings" >&2; exit 1
    fi
    grep -q "Invalid value for variable" <<< "$out" || { echo "$out" >&2; exit 1; }
  )
  echo "ok: refused $(jq -c '.' <<< "$settings")"
}

cd "$deployment"
terraform init -backend=false -input=false >/dev/null
set_json='{"TF_VAR_agent_approval": {"digests": ["3333333333333333333333333333333333333333333333333333333333333333"], "prompt": "dup-investigate-a5/3"}}'
run_case "$set_json" set
run_case '{}' unset
run_case '{"TF_VAR_agent_approval": ""}' unset
run_case '{"TF_VAR_agent_approval": null}' unset  # the literal null parses as null
subject_json='{"TF_VAR_agent_check_subject": "6666666666666666666666666666666666666666666666666666666666666666"}'
run_case "$subject_json" subject
run_case '{}' unset
run_case '{"TF_VAR_agent_check_subject": ""}' unset
refused_case '{"TF_VAR_agent_check_subject": null}'  # becomes the string "null": refused

# Adding and removing the approval each plan exactly one in-place update of the consume job:
# no job is created, replaced or destroyed (plan_guard alone would also accept no change).
plan="$(terraform test -no-color -verbose -test-directory=tests-settings/inplace)"
changes="$(grep -E '^  # .* (will be|must be) ' <<< "$plan" | sed -E 's/^  # //')"
expected='module.platform.azurerm_container_app_job.this["worker"] will be updated in-place
module.platform.azurerm_container_app_job.this["worker"] will be updated in-place'
[[ "$changes" == "$expected" ]] || { echo "unexpected changes:"; echo "$changes"; exit 1; } >&2
[[ "$(grep -c '^Plan: 0 to add, 1 to change, 0 to destroy.$' <<< "$plan")" == 2 ]] \
  || { echo "expected two one-change plans" >&2; exit 1; }
echo "ok: approval added and removed are in-place updates of the consume job only"

# Setting and clearing the subject keep the permanent agent-check job: never deleted.
plan="$(terraform test -no-color -verbose -test-directory=tests-settings/inplace_subject)"
changes="$(grep -E '^  # .* (will be|must be) ' <<< "$plan" | sed -E 's/^  # //')"
expected='module.platform.azurerm_container_app_job.this["agent-check"] will be updated in-place
module.platform.azurerm_container_app_job.this["agent-check"] will be updated in-place'
[[ "$changes" == "$expected" ]] || { echo "unexpected changes:"; echo "$changes"; exit 1; } >&2
[[ "$(grep -c '^Plan: 0 to add, 1 to change, 0 to destroy.$' <<< "$plan")" == 2 ]] \
  || { echo "expected two one-change plans" >&2; exit 1; }
echo "ok: subject set and cleared are in-place updates of agent-check only"
echo "settings path: ok"
