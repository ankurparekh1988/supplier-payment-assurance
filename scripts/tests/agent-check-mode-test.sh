#!/usr/bin/env bash
# The hosted-run agent-check mode, offline: az is a stub that records every call, so each
# refusal is proven to happen before any start, and only the allowlisted line is kept.
set -euo pipefail
root="$(cd "$(dirname "$0")/../.." && pwd)"
stubs="$(mktemp -d)"
trap 'rm -rf "$stubs"' EXIT
D="sha256:$(printf 'a%.0s' {1..64})"
OTHER="sha256:$(printf 'b%.0s' {1..64})"

cat > "$stubs/az" <<'STUB'
#!/usr/bin/env bash
echo "$*" >> "$AZ_CALLS"
case "$*" in
  "containerapp job show "*) echo "crmock.azurecr.io/spa@$TEMPLATE_DIGEST" ;;
  "containerapp job execution list "*) echo "$RUNNING" ;;
  "containerapp job start "*) echo "caj-spa-agent-check-abc12" ;;
  "containerapp job execution show "*"properties.status"*) echo "$STATUS" ;;
  "containerapp job execution show "*) echo "crmock.azurecr.io/spa@$EXEC_DIGEST" ;;
  "config set "*) ;;
  "resource list "*) echo "log-mock" ;;
  "monitor log-analytics workspace show "*) echo "00000000-0000-0000-0000-00000000c0de" ;;
  "monitor log-analytics query "*) echo "$LOG_JSON" ;;
  *) echo "unexpected az call: $*" >&2; exit 9 ;;
esac
STUB
chmod +x "$stubs/az"

codes="subject,qualify,reads,members,scope,base_tables,functions,views_unset,views_auditor,views_other_tenant"
counts="case_ref=0123456789abcdef revision=3 members=2 flags=1 distinct_names=1 plain_names=1 longest_name_bytes=34"
result="agent_check result=ok codes=$codes $counts"
ok_log="[{\"Log_s\":\"INFO spa.jobs starting tenant 0b0e2c4a-1111-4111-8111-111111111111\"},
{\"Log_s\":\"INFO spa.jobs $result\"}]"

run() {  # expected exit, attempt, then KEY=VALUE overrides
  local want="$1" attempt="$2"; shift 2
  : > "$stubs/calls"
  local got=0
  env PATH="$stubs:$PATH" AZ_CALLS="$stubs/calls" SPA_LOG_WAIT_SECONDS=0 \
    TEMPLATE_DIGEST="$D" EXEC_DIGEST="$D" RUNNING='[]' STATUS=Succeeded LOG_JSON="$ok_log" "$@" \
    bash "$root/scripts/hosted/agent-check-run.sh" rg-spa caj-spa-agent-check "$D" "$attempt" \
    "$stubs/out" > "$stubs/stdout" 2>&1 || got=$?
  [[ "$got" == "$want" ]] || { echo "expected exit $want, got $got"; cat "$stubs/stdout"; exit 1; }
}
started() { grep -q '^containerapp job start ' "$stubs/calls"; }

run 0 1
[[ "$(cat "$stubs/out")" == "$result" ]] \
  || { echo "kept more than the result line"; cat "$stubs/out"; exit 1; }
! grep -q '0b0e2c4a' "$stubs/out" || { echo "an identifier was copied"; exit 1; }
echo "ok: a passing run keeps only the result line"

# The same output path again, with no log at all: the earlier success must not survive.
run 1 1 LOG_JSON='[]'
[[ ! -s "$stubs/out" ]] || { echo "an earlier result survived an empty log"; cat "$stubs/out"; exit 1; }
echo "ok: an empty log fails and clears an earlier result"

run 1 2
! started || { echo "a rerun started the job"; exit 1; }
echo "ok: a rerun is refused before any start"

run 1 1 TEMPLATE_DIGEST="$OTHER"
! started || { echo "started on another image"; exit 1; }
echo "ok: a template on another image is refused before any start"

run 1 1 RUNNING='[{"properties":{"status":"Running"}}]'
! started || { echo "started alongside a running execution"; exit 1; }
echo "ok: an earlier running execution is refused before any start"

run 1 1 EXEC_DIGEST="$OTHER"
echo "ok: an execution on another image fails the evidence"

run 1 1 LOG_JSON='[{"Log_s":"INFO spa.jobs agent_check result=fail codes=subject_count candidates=2"}]'
echo "ok: a failed check fails the mode"

run 1 1 LOG_JSON='[{"Log_s":"INFO spa.jobs something else"}]'
echo "ok: a missing result line fails the mode"
run 1 1 STATUS=Failed LOG_JSON='[{"Log_s":"ERROR spa.jobs agent_check.no_subject"}]'
[[ "$(cat "$stubs/out")" == "agent_check.no_subject" ]] || { echo "the refusal code was lost"; exit 1; }
echo "ok: a run without a subject fails at once with its code"

crash='ERROR spa.jobs outbox.job_failed command=agent-check error=OperationalError sqlstate=57P01 where=spa.agent_check:_candidates'
run 1 1 STATUS=Failed LOG_JSON="[{\"Log_s\":\"$crash\"}]"
grep -qx 'outbox.job_failed command=agent-check error=OperationalError sqlstate=57P01 where=spa.agent_check:_candidates' "$stubs/out" \
  || { echo "the crash line wasn't kept"; cat "$stubs/out"; exit 1; }
echo "ok: a crashed run fails with its class, sqlstate and step only"

run 1 1 LOG_JSON='[{"Log_s":"INFO spa.jobs agent_check result=ok codes=subject,qualify case_ref=0123456789abcdef"}]'
echo "ok: a truncated result line never passes"

# A line with any field, code or format outside the known forms is refused unseen.
marker="0123456789abcdef0123456789abcdef"
unseen() {  # the synthetic marker reached neither stream nor the collected file
  ! grep -q "$marker" "$stubs/stdout" || { echo "the marker was printed"; exit 1; }
  [[ ! -e "$stubs/out" ]] || ! grep -q "$marker" "$stubs/out" \
    || { echo "the marker was collected"; exit 1; }
}
for line in \
  "agent_check result=fail codes=subject_count candidates=2 requester_oid=$marker" \
  "agent_check result=ok codes=$codes $counts requester_oid=$marker" \
  "agent_check result=fail codes=subject_$marker" \
  "agent_check result=fail codes=qualify_$marker" \
  "agent_check.no_subject $marker" \
  "outbox.job_failed command=agent-check error=RuntimeError where=spa.jobs:_agent_check tenant=$marker"; do
  rm -f "$stubs/out"
  run 1 1 STATUS=Failed LOG_JSON="[{\"Log_s\":\"INFO spa.jobs $line\"}]"
  unseen
  grep -q '^::error::Refused an unexpected agent-check log line$' "$stubs/stdout" \
    || { echo "not refused as unexpected: $line"; cat "$stubs/stdout"; exit 1; }
done
rm -f "$stubs/out"
run 1 1 LOG_JSON="[{\"Log_s\":\"INFO spa.jobs $result\"},{\"Log_s\":\"INFO spa.jobs agent_check result=fail codes=members x=$marker\"}]"
unseen
echo "ok: an unexpected field, code or format is refused without being shown or kept"

for code in window setup view_read foreign_fixture qualify_run_not_started reads_tool_failed; do
  run 1 1 LOG_JSON="[{\"Log_s\":\"INFO spa.jobs agent_check result=fail codes=$code\"}]"
  [[ "$(cat "$stubs/out")" == "agent_check result=fail codes=$code" ]] \
    || { echo "a known failure wasn't kept: $code"; cat "$stubs/stdout"; exit 1; }
done
echo "ok: each known failure code is kept"
echo "agent-check mode: ok"
