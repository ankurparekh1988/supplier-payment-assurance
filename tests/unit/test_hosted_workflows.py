"""Hosted workflow steps run as written, with az and the report stubbed: what they conclude."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

REPO = Path(__file__).resolve().parents[2]
WORKFLOWS = REPO / ".github" / "workflows"
BASH = shutil.which("bash")
needs_bash = pytest.mark.skipif(BASH is None, reason="needs bash")


def _load(path: Path) -> dict[Any, Any]:
    # PyYAML reads the "on:" key as True.
    return dict(yaml.safe_load(path.read_text(encoding="utf-8")))


def _step(steps: list[dict[str, Any]], key: str, value: str) -> dict[str, Any]:
    return next(step for step in steps if step.get(key) == value)


def _run(
    script: str, tmp_path: Path, env: dict[str, str], stubs: dict[str, str]
) -> tuple[int, dict[str, str], str]:
    """Run a step's script the way Actions does, with the named commands stubbed."""
    assert "${{" not in script, "expressions belong in the step's env, not its script"
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir(exist_ok=True)
    for name, body in stubs.items():
        stub = bin_dir / name
        stub.write_text(f"#!/usr/bin/env bash\n{body}\n", encoding="utf-8", newline="\n")
        stub.chmod(0o755)
    names = ("GITHUB_OUTPUT", "GITHUB_STEP_SUMMARY", "GITHUB_ENV")
    files = {k: tmp_path / k.lower() for k in names}
    for path in files.values():
        path.write_text("", encoding="utf-8")
    full_env = {
        **os.environ,
        **{k: str(v) for k, v in files.items()},
        "RUNNER_TEMP": str(tmp_path),
        "PATH": f"{bin_dir}{os.pathsep}{os.environ['PATH']}",
        **env,
    }
    done = subprocess.run(  # noqa: S603
        [str(BASH), "--noprofile", "--norc", "-eo", "pipefail", "-c", script],
        cwd=REPO,
        env=full_env,
        capture_output=True,
        text=True,
        check=False,
    )
    outputs = dict(
        line.split("=", 1)
        for line in files["GITHUB_OUTPUT"].read_text(encoding="utf-8").splitlines()
        if "=" in line
    )
    return done.returncode, outputs, done.stdout + files["GITHUB_STEP_SUMMARY"].read_text()


# --- window-context: a positively read empty group is inactive, for monitoring only ---------

CONTEXT = _load(WORKFLOWS / "window-context.yml")
READ = _step(CONTEXT["jobs"]["read"]["steps"], "id", "read")
AZ = (
    'if [[ -n "${AZ_FAIL:-}" ]]; then echo "ERROR: Forbidden" >&2; exit 1; fi\n'
    'printf "%s" "$AZ_OUT"'
)


def _read(tmp_path: Path, *, listed: str, empty_is_inactive: bool, fail: bool = False) -> Any:
    env = {
        "RG": "rg-spa-dev-uks",
        "EMPTY_IS_INACTIVE": "true" if empty_is_inactive else "false",
        "AZ_OUT": listed,
        "AZ_FAIL": "1" if fail else "",
    }
    return _run(READ["run"], tmp_path, env, {"az": AZ})


@needs_bash
def test_an_empty_group_read_successfully_is_inactive_for_monitoring(tmp_path: Path) -> None:
    code, outputs, _ = _read(tmp_path, listed="[]", empty_is_inactive=True)
    assert code == 0
    assert outputs["active"] == "false" and outputs["epoch"] == "" and outputs["outputs"] == "{}"


@needs_bash
@pytest.mark.parametrize(
    ("listed", "fail", "empty_is_inactive"),
    [
        ("[]", False, False),  # close, teardown, maintenance: still refused
        ("[]", True, True),  # a failed read is never taken for an empty group
        ("{}", False, True),  # not an inventory
        ('[{"id": "x", "tags": {}}]', False, True),  # resources, but no window's tags
    ],
)
def test_anything_but_a_positively_empty_group_stays_strict(
    tmp_path: Path, listed: str, fail: bool, empty_is_inactive: bool
) -> None:
    code, outputs, _ = _read(
        tmp_path, listed=listed, empty_is_inactive=empty_is_inactive, fail=fail
    )
    assert code != 0
    assert "active" not in outputs


@pytest.mark.parametrize(
    ("workflow", "allowed"),
    [
        ("cost-report.yml", True),
        ("nonterminal-check.yml", True),
        ("reaper.yml", None),
        ("window-close.yml", None),
        ("teardown.yml", None),
        ("maintain.yml", None),
    ],
)
def test_only_monitoring_callers_accept_an_empty_group(workflow: str, allowed: bool | None) -> None:
    jobs = _load(WORKFLOWS / workflow)["jobs"].values()
    callers = [j for j in jobs if str(j.get("uses", "")).endswith("window-context.yml")]
    assert callers
    assert {(j.get("with") or {}).get("empty-is-inactive") for j in callers} == {allowed}


# --- c14: a report that couldn't be made is unknown, explicitly ---------------------------

C14 = _load(WORKFLOWS / "c14.yml")
REPORT_JOB = C14["jobs"]["report"]
REPORT = _step(REPORT_JOB["steps"], "id", "report")
REPORT_ENV = {
    "SUBSCRIPTION": "sub",
    "WINDOW_GROUP": "rg-spa-dev-uks",
    "BOOTSTRAP_GROUP": "rg-spa-bootstrap-uks",
    "DATA_ACCOUNT": "stdata",
    "SETTINGS": '{"TF_STATE_STORAGE_ACCOUNT": "ststate"}',
    "SNAPSHOT": "false",
    "GATE": "",
}


# The stub writes exactly what it's told: a status (or none), an exit code, a ledger file.
REPORT_STUB = """out="$RUNNER_TEMP/cost"; mkdir -p "$out"
if [[ "$STUB_STATUS" != "none" ]]; then printf '%s' "$STUB_STATUS" > "$out/status.json"; fi
if [[ -n "$STUB_LEDGER" ]]; then echo "{}" > "$out/ledger.json"; fi
echo "report" > "$out/cost-report.md"
exit "$STUB_EXIT"
"""
OK = {"stop": False, "may_open": True, "live": False, "reported_at": "2026-12-09T12:00:00Z"}
STOP = {"stop": True, "may_open": False, "live": True, "reported_at": "2026-12-09T12:00:00Z"}
FAILED = {"failed": "throttled", "http_status": 429, "may_open": False, "live": False}
UNKNOWN = {"stop": "", "may_open": "false", "live": "", "reported_at": ""}


def _report(
    tmp_path: Path, status: Any, code: int, *, ledger: bool = True, snapshot: bool = False
) -> tuple[int, dict[str, str], str]:
    env = REPORT_ENV | {
        "STUB_STATUS": "none"
        if status is None
        else (status if isinstance(status, str) else json.dumps(status)),
        "STUB_EXIT": str(code),
        "STUB_LEDGER": "1" if ledger else "",
        "SNAPSHOT": "true" if snapshot else "false",
    }
    return _run(REPORT["run"], tmp_path, env, {"python3": REPORT_STUB})


@needs_bash
@pytest.mark.parametrize(
    ("status", "code", "snapshot", "expected"),
    [
        (OK, 0, False, {"stop": "false", "may_open": "true", "live": "false"}),
        (STOP, 1, False, {"stop": "true", "may_open": "false", "live": "true"}),
        (STOP, 0, True, {"stop": "true", "may_open": "false", "live": "true"}),  # a snapshot
    ],
)
def test_a_valid_completed_report_is_taken_and_its_ledger_uploaded(
    tmp_path: Path, status: Any, code: int, snapshot: bool, expected: dict[str, str]
) -> None:
    exit_code, outputs, _ = _report(tmp_path, status, code, snapshot=snapshot)
    assert exit_code == code
    assert {k: outputs.get(k) for k in expected} == expected
    assert outputs.get("ledger") == "written"


@needs_bash
def test_a_valid_failed_report_is_unknown_with_its_known_liveness(tmp_path: Path) -> None:
    exit_code, outputs, _ = _report(tmp_path, FAILED, 2)  # a ledger file is left behind
    assert exit_code == 2
    assert outputs == UNKNOWN | {"live": "false"}
    assert "ledger" not in outputs


@needs_bash
@pytest.mark.parametrize(
    ("status", "code"),
    [
        (None, 3),  # crashed: no status
        (None, 0),  # no status, yet exit 0
        ("", 0),  # empty
        ("[]", 0),  # not an object
        ({"stop": False}, 0),  # incomplete
        (OK | {"stop": "false"}, 0),  # wrong type
        (OK | {"reported_at": ""}, 0),  # no time
        (OK, 2),  # a "valid" report with a failure's exit
        (OK, 1),  # needs the owner, yet says it may open
        (STOP, 0),  # says stop, yet exits 0 outside a snapshot
        (FAILED, 0),  # a failure that exits 0
        (FAILED | {"stop": False}, 2),  # a failure with a stop value
        ({k: v for k, v in FAILED.items() if k != "live"}, 2),  # incomplete failure
        (FAILED | {"failed": ""}, 2),  # unnamed failure
    ],
)
def test_a_missing_incomplete_or_inconsistent_status_is_unknown(
    tmp_path: Path, status: Any, code: int
) -> None:
    exit_code, outputs, shown = _report(tmp_path, status, code)
    assert exit_code != 0
    assert outputs == UNKNOWN
    assert "ledger" not in outputs  # the file exists, but nothing was validly measured
    assert "UNKNOWN" in shown


def test_only_a_written_ledger_is_uploaded() -> None:
    upload = next(
        s for s in REPORT_JOB["steps"] if "ledger" in str((s.get("with") or {}).get("name"))
    )
    assert "steps.report.outputs.ledger == 'written'" in upload["if"]


# --- the alert address: a dev-plan secret, never a setting --------------------------------

SETUP = _load(REPO / ".github" / "actions" / "terraform-setup" / "action.yml")
EXPORT = _step(SETUP["runs"]["steps"], "name", "Export settings")


@needs_bash
@pytest.mark.parametrize(
    ("settings", "tf_vars"),
    [('{"TF_VAR_alert_email": "a@b.c"}', "{}"), ("{}", '{"alert_email": "a@b.c"}')],
)
def test_settings_or_vars_holding_the_alert_address_are_refused(
    tmp_path: Path, settings: str, tf_vars: str
) -> None:
    code, _, _ = _run(EXPORT["run"], tmp_path, {"SETTINGS": settings, "VARS": tf_vars}, {})
    assert code != 0
    assert (tmp_path / "github_env").read_text(encoding="utf-8") == ""


@needs_bash
def test_ordinary_settings_are_exported(tmp_path: Path) -> None:
    code, _, _ = _run(EXPORT["run"], tmp_path, {"SETTINGS": '{"A": "1"}', "VARS": "{}"}, {})
    assert code == 0
    assert "A=1" in (tmp_path / "github_env").read_text(encoding="utf-8")


def test_only_the_plan_step_receives_the_alert_secret() -> None:
    plan = _step(_load(WORKFLOWS / "terraform.yml")["jobs"]["plan"]["steps"], "id", "plan")
    assert plan["env"]["TF_VAR_alert_email"] == "${{ secrets.ALERT_EMAIL }}"
    uses = [p for p in WORKFLOWS.glob("*.yml") if "ALERT_EMAIL" in p.read_text(encoding="utf-8")]
    assert uses == [WORKFLOWS / "terraform.yml"]
    assert (WORKFLOWS / "terraform.yml").read_text(encoding="utf-8").count("ALERT_EMAIL") == 2


# The platform is planned in Actions, whose step summary shows the plan publicly. The bootstrap
# is planned and applied only on the owner's workstation, so its plans never reach a log.
@pytest.mark.parametrize(
    "path", ["infra/deployments/platform/variables.tf", "infra/stacks/platform/variables.tf"]
)
def test_the_alert_address_is_sensitive_wherever_ci_plans_it(path: str) -> None:
    text = (REPO / path).read_text(encoding="utf-8")
    block = re.search(r'variable "alert_email" \{(.*?)\n\}', text, re.DOTALL)
    assert block and re.search(r"^\s*sensitive\s*=\s*true\s*$", block.group(1), re.MULTILINE)


def test_status_json_examples_parse() -> None:
    # The stub's lines are what c14.py writes; keep them valid JSON.
    for line in ('{"failed": "throttled", "http_status": 429, "may_open": false, "live": false}',):
        assert json.loads(line)["failed"] == "throttled"


# --- outbox-age: the attended nonterminal-age fallback (D6) -------------------------------

AGE = _load(WORKFLOWS / "outbox-age.yml")
AGE_CHECK = _step(AGE["jobs"]["check"]["steps"], "id", "check")
AGE_EPOCH = "11111111-1111-4111-8111-111111111111"
AGE_SINCE = "2026-12-14T14:50:00Z"
AGE_AT = "2026-12-14T15:00:00Z"
OTHER = "22222222-2222-4222-8222-222222222222"
UV = """ev=""
printf '%s\\n' "$@" > "$RUNNER_TEMP/uv-args"
while [[ $# -gt 0 ]]; do [[ "$1" == "--evidence" ]] && ev="$2"; shift; done
if [[ -n "$STUB_LINE" ]]; then echo "$STUB_LINE"; fi
if [[ -n "$STUB_EVIDENCE" ]]; then printf '%s' "$STUB_EVIDENCE" > "$ev"; fi
exit "$STUB_EXIT"
"""
needs_jq = pytest.mark.skipif(shutil.which("jq") is None, reason="needs jq")


def test_the_age_check_is_owner_dispatched_as_the_migrator_and_bound_to_the_window() -> None:
    assert AGE.get("on", AGE.get(True)) == {"workflow_dispatch": None}  # no schedule
    context = AGE["jobs"]["context"]
    assert context["uses"].endswith("window-context.yml")
    assert context["with"] == {"empty-is-inactive": True}
    check = AGE["jobs"]["check"]
    assert check["environment"] == "dev-migrate"
    login = next(s for s in check["steps"] if str(s.get("uses", "")).startswith("azure/login"))
    assert login["with"]["client-id"] == "${{ secrets.AZURE_CLIENT_ID_MIGRATE }}"
    assert AGE["permissions"] == {"contents": "read", "id-token": "write", "actions": "read"}
    assert AGE["jobs"]["escalate"]["permissions"] == {"contents": "read", "issues": "write"}
    assert AGE_CHECK["env"]["ACTIVE_SINCE"] == "${{ needs.context.outputs.active_since }}"


def test_a_deployed_window_is_read_active_or_not_and_no_window_never() -> None:
    steps = AGE["jobs"]["check"]["steps"]
    gated = [s for s in steps if s is not AGE_CHECK and "checkout" not in str(s.get("uses", ""))]
    gated = [s for s in gated if "upload-artifact" not in str(s.get("uses", ""))]
    assert gated and {s.get("if") for s in gated} == {"needs.context.outputs.epoch != ''"}


def test_the_previous_check_is_the_newest_from_main_across_every_page() -> None:
    fetch = next(s for s in AGE["jobs"]["check"]["steps"] if "previous" in s.get("name", ""))
    assert "--paginate" in fetch["run"]
    assert '.workflow_run.head_branch == "main"' in fetch["run"]


def test_a_failed_upload_or_any_failed_job_escalates_as_incomplete() -> None:
    escalate = AGE["jobs"]["escalate"]
    condition = " ".join(escalate["if"].split())
    assert "needs.check.result != 'success'" in condition
    for quiet in ("inactive", "qualified"):
        assert f"needs.check.outputs.result != '{quiet}'" in condition
    result = escalate["steps"][0]["env"]["RESULT"]
    assert "'incomplete'" in result and "needs.check.result" in result


def _age(
    tmp_path: Path,
    *,
    epoch: str = AGE_EPOCH,
    active: bool | str = True,
    since: str = AGE_SINCE,
    line: str = "",
    evidence: str = "",
    code: int = 0,
) -> tuple[int, dict[str, str], str]:
    env = {
        "ACTIVE": active if isinstance(active, str) else ("true" if active else "false"),
        "ACTIVE_SINCE": since,
        "EPOCH": epoch,
        "OUTPUTS": '{"hosted_target": {"fqdn": "db.example", "database": "spa"}}',
        "AZURE_CLIENT_ID": "client",
        "AZURE_TENANT_ID": "tenant",
        "STUB_LINE": line,
        "STUB_EVIDENCE": evidence,
        "STUB_EXIT": str(code),
    }
    return _run(AGE_CHECK["run"], tmp_path, env, {"uv": UV})


def _completed(result: str, epoch: str = AGE_EPOCH, at: str = AGE_AT) -> str:
    return (
        f"outbox-age: result={result} epoch={epoch} coverage=kept tenants=3 live=0 overdue=0 "
        f"oldest_age_s=none active_since={AGE_SINCE} started_at={at} checked_at={at}"
    )


def _written(result: str, epoch: str = AGE_EPOCH, at: str = AGE_AT) -> str:
    return json.dumps({"epoch": epoch, "result": result, "checked_at": at})


def _uv_args(tmp_path: Path) -> list[str]:
    return (tmp_path / "uv-args").read_text(encoding="utf-8").splitlines()


@needs_bash
def test_no_window_is_inactive_without_touching_the_database(tmp_path: Path) -> None:
    code, outputs, _ = _age(tmp_path, epoch="", active=False, since="")
    assert (code, outputs) == (0, {"result": "inactive"})
    assert not (tmp_path / "uv-args").exists()


@needs_bash
@pytest.mark.parametrize(
    ("epoch", "active"), [(AGE_EPOCH, ""), (AGE_EPOCH, "unknown"), ("", ""), ("", "true")]
)
def test_a_window_state_not_read_as_true_or_false_is_unknown(
    tmp_path: Path, epoch: str, active: str
) -> None:
    code, outputs, _ = _age(tmp_path, epoch=epoch, active=active, since="")
    assert code != 0 and outputs == {"result": "unknown"}
    assert not (tmp_path / "uv-args").exists()


def test_overlapping_checks_queue_rather_than_run_together() -> None:
    assert AGE["concurrency"] == {"group": "outbox-age", "queue": "max"}


AGE_PREVIOUS = next(s for s in AGE["jobs"]["check"]["steps"] if "previous" in s.get("name", ""))
GH = """printf '%s\n' "$*" >> "$RUNNER_TEMP/gh-calls"
case "$*" in
  *"/actions/artifacts?"*) printf '%s' "$STUB_LISTED" ;;
  *"/actions/runs/"*) printf '%s' "$STUB_PATH" ;;
  *"/zip"*) printf 'zip' ;;
esac
"""
UNZIP = """dest=""
while [[ $# -gt 0 ]]; do [[ "$1" == "-d" ]] && dest="$2"; shift; done
mkdir -p "$dest"
if [[ -n "$STUB_HAS_EVIDENCE" ]]; then echo '{}' > "$dest/evidence.json"; fi
"""


def _previous(
    tmp_path: Path, listed: str, path: str = ".github/workflows/outbox-age.yml", has: bool = True
) -> tuple[int, list[str]]:
    env = {
        "GH_TOKEN": "token",
        "EPOCH": AGE_EPOCH,
        "GITHUB_REPOSITORY": "owner/repo",
        "STUB_LISTED": listed,
        "STUB_PATH": path,
        "STUB_HAS_EVIDENCE": "1" if has else "",
    }
    code, _, _ = _run(AGE_PREVIOUS["run"], tmp_path, env, {"gh": GH, "unzip": UNZIP})
    calls = tmp_path / "gh-calls"
    return code, calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


@needs_bash
def test_no_earlier_check_leaves_no_previous_evidence(tmp_path: Path) -> None:
    code, _ = _previous(tmp_path, "")
    assert code == 0 and not (tmp_path / "previous" / "evidence.json").exists()


@needs_bash
def test_the_newest_earlier_check_from_this_workflow_is_used(tmp_path: Path) -> None:
    # Pages come in any order: neither the first line nor the last is the newest here.
    listed = "2026-12-14T14:45:00Z 9 90\n2026-12-14T14:50:00Z 8 80\n2026-12-14T14:40:00Z 7 70\n"
    code, calls = _previous(tmp_path, listed)
    assert code == 0 and (tmp_path / "previous" / "evidence.json").exists()
    assert any(c.endswith("actions/runs/80 --jq .path") for c in calls), calls
    assert any("actions/artifacts/8/zip" in c for c in calls), calls


@needs_bash
@pytest.mark.parametrize(
    ("path", "has"),
    [(".github/workflows/other.yml", True), (".github/workflows/outbox-age.yml", False)],
)
def test_evidence_from_another_workflow_or_without_its_file_is_refused(
    tmp_path: Path, path: str, has: bool
) -> None:
    code, _ = _previous(tmp_path, "2026-12-14T14:50:00Z 8 80\n", path=path, has=has)
    assert code != 0


@needs_bash
def test_an_active_window_is_checked_from_its_activation(tmp_path: Path) -> None:
    code, outputs, _ = _age(tmp_path, line=_completed("ok"), evidence=_written("ok"))
    assert (code, outputs["result"]) == (0, "ok")
    args = _uv_args(tmp_path)
    assert args[args.index("--active-since") + 1] == AGE_SINCE


@needs_bash
def test_an_active_window_without_its_activation_time_is_unknown(tmp_path: Path) -> None:
    code, outputs, _ = _age(tmp_path, since="")
    assert code != 0 and outputs["result"] == "unknown" and "evidence" not in outputs
    assert not (tmp_path / "uv-args").exists()


@needs_bash
def test_a_window_not_yet_active_is_the_pre_activation_qualification(tmp_path: Path) -> None:
    line, evidence = _completed("qualified"), _written("qualified")
    code, outputs, _ = _age(tmp_path, active=False, since="", line=line, evidence=evidence)
    assert (code, outputs["result"], outputs.get("evidence")) == (0, "qualified", "written")
    assert "--active-since" not in _uv_args(tmp_path)


@needs_bash
@pytest.mark.parametrize(
    ("line", "evidence", "exit_code", "result", "written"),
    [
        (_completed("ok"), _written("ok"), 0, "ok", True),
        (_completed("overdue"), _written("overdue"), 1, "overdue", True),
        (_completed("unknown"), _written("unknown"), 3, "unknown", True),  # a gap: still evidence
        ("outbox-age: result=unknown reason=timeout", "", 3, "unknown", False),
        (_completed("ok", OTHER), _written("ok"), 0, "unknown", False),
        ("", "", 0, "unknown", False),  # exit 0 with no completion line
        (_completed("ok"), "", 0, "unknown", False),  # a line but no evidence file
        (_completed("overdue"), _written("overdue"), 0, "unknown", False),  # exit disagrees
        # The evidence itself must be this check's: its window, result and time.
        (_completed("ok"), _written("ok", OTHER), 0, "unknown", False),
        (_completed("ok"), _written("overdue"), 0, "unknown", False),
        (_completed("ok"), _written("ok", at="2026-12-14T14:00:00Z"), 0, "unknown", False),
        (_completed("ok"), "not json", 0, "unknown", False),
    ],
)
def test_only_a_completed_check_of_this_window_counts(
    tmp_path: Path, line: str, evidence: str, exit_code: int, result: str, written: bool
) -> None:
    code, outputs, _ = _age(tmp_path, line=line, evidence=evidence, code=exit_code)
    assert outputs["result"] == result
    assert (outputs.get("evidence") == "written") is written
    assert (code == 0) is (result == "ok")


# --- window-context: when the current active period began ---------------------------------

SINCE_FILTER = REPO / "scripts" / "window" / "active-since.jq"


def _app(at: Any, *, ingress: bool = True) -> dict[str, Any]:
    configuration = {"ingress": {"external": True} if ingress else None}
    return {"properties": {"configuration": configuration}, "systemData": {"lastModifiedAt": at}}


def _job(at: Any, trigger: str = "Schedule") -> dict[str, Any]:
    configuration = {"triggerType": trigger}
    return {"properties": {"configuration": configuration}, "systemData": {"lastModifiedAt": at}}


def _since(tmp_path: Path, api: Any, jobs: Any) -> tuple[int, str]:
    (tmp_path / "api.json").write_text(json.dumps(api), encoding="utf-8")
    (tmp_path / "jobs.json").write_text(json.dumps(jobs), encoding="utf-8")
    done = subprocess.run(  # noqa: S603
        [
            str(shutil.which("jq")),
            "-rn",
            "--slurpfile",
            "api",
            str(tmp_path / "api.json"),
            "--slurpfile",
            "jobs",
            str(tmp_path / "jobs.json"),
            "-f",
            str(SINCE_FILTER),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    return done.returncode, done.stdout.strip()


@needs_jq
def test_activation_began_at_the_earliest_change_among_what_it_switched_on(tmp_path: Path) -> None:
    api = _app("2026-12-14T15:00:20.1234567+00:00")
    jobs = [_job("2026-12-14T15:00:05Z"), _job("2026-12-14T16:00:00Z", trigger="Manual")]
    assert _since(tmp_path, api, jobs) == (0, "2026-12-14T15:00:05Z")
    # An API without ingress wasn't switched on: only the triggered job counts.
    quiet = _app("2026-12-14T13:00:00Z", ingress=False)
    assert _since(tmp_path, quiet, [_job("2026-12-14T15:00:05Z")]) == (0, "2026-12-14T15:00:05Z")


@needs_jq
@pytest.mark.parametrize("at", [None, "2026-12-14T16:00:05+01:00", "yesterday"])
def test_an_unreadable_change_time_gives_no_activation_time(tmp_path: Path, at: Any) -> None:
    code, since = _since(tmp_path, _app("2026-12-14T15:00:20Z"), [_job(at)])
    assert code != 0 or since == ""


def test_window_context_reports_the_activation_time_without_failing_its_callers() -> None:
    outputs = (CONTEXT.get("on") or CONTEXT[True])["workflow_call"]["outputs"]
    assert outputs["active_since"]["value"] == "${{ jobs.read.outputs.active_since }}"
    assert "active-since.jq" in READ["run"] and "|| true" in READ["run"]


@needs_bash
def test_an_empty_group_has_no_activation_time(tmp_path: Path) -> None:
    code, outputs, _ = _read(tmp_path, listed="[]", empty_is_inactive=True)
    assert code == 0 and outputs["active_since"] == ""


# --- window-open: a skipped optional job never skips the open path ------------------------

_STATUS = re.compile(r"\b(always|cancelled|success|failure)\(\)")


def _conditional_ancestors(jobs: dict[str, Any], name: str) -> set[str]:
    """Upstream jobs that run only on a condition, so may be skipped."""
    found: set[str] = set()
    pending = list(jobs[name].get("needs") or [])
    while pending:
        upstream = pending.pop()
        if upstream in found or upstream not in jobs:
            continue
        if jobs[upstream].get("if"):
            found.add(upstream)
        pending.extend(jobs[upstream].get("needs") or [])
    return found


def test_a_new_window_is_not_skipped_by_its_optional_relations_count() -> None:
    # GitHub skips every job downstream of a skipped one unless its condition names a status
    # function; `relations` is skipped for every new window (there is no database yet).
    jobs = _load(WORKFLOWS / "window-open.yml")["jobs"]
    silent = [
        name
        for name, job in jobs.items()
        if _conditional_ancestors(jobs, name) and not _STATUS.search(str(job.get("if") or ""))
    ]
    assert silent == []


# --- Azure identifiers: secrets, so public logs mask them ----------------------------------

IDENTIFIERS = (
    "AZURE_SUBSCRIPTION_ID",
    "AZURE_TENANT_ID",
    "AZURE_CLIENT_ID_CHECKPOINT",
    "AZURE_CLIENT_ID_COST",
    "AZURE_CLIENT_ID_DEPLOY",
    "AZURE_CLIENT_ID_MIGRATE",
    "AZURE_CLIENT_ID_PLAN",
    "AZURE_CLIENT_ID_REAPER",
    "SPA_CHECKPOINT_PRINCIPAL_ID",
    "SPA_MIGRATOR_PRINCIPAL_ID",
)
IDENTITY_SETTINGS = {
    "ARM_SUBSCRIPTION_ID": "${{ secrets.AZURE_SUBSCRIPTION_ID }}",
    "ARM_TENANT_ID": "${{ secrets.AZURE_TENANT_ID }}",
    "TF_VAR_deploy_principal_id": "${{ secrets.SPA_DEPLOY_PRINCIPAL_ID }}",
    "TF_VAR_entra_allowed_tenants": "${{ secrets.AZURE_TENANT_ID }}",
}
BACKEND_SETTINGS = {k: IDENTITY_SETTINGS[k] for k in ("ARM_SUBSCRIPTION_ID", "ARM_TENANT_ID")}
DEFINITIONS = sorted(
    [*WORKFLOWS.glob("*.yml"), *(REPO / ".github" / "actions").glob("*/action.yml")]
)
SUBSCRIPTION = "0A1B2C3D-4E5F-4A6B-8C7D-9E0F1A2B3C4D"
HIDDEN = (
    "/subscriptions/<subscription>/resourcegroups/rg-spa-dev-uks/providers/microsoft.web/sites/"
)


def _values(node: Any, key: str) -> list[Any]:
    """Every value under ``key``, at any depth."""
    if isinstance(node, dict):
        found = [v for k, v in node.items() if k == key]
        return found + [x for v in node.values() for x in _values(v, key)]
    if isinstance(node, list):
        return [x for v in node for x in _values(v, key)]
    return []


@pytest.mark.parametrize("path", DEFINITIONS, ids=lambda p: p.parent.name + "/" + p.name)
def test_no_identifier_is_read_from_a_repository_variable(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert re.findall(rf"vars\.({'|'.join(IDENTIFIERS)})\b", text) == []


@pytest.mark.parametrize("path", DEFINITIONS, ids=lambda p: p.parent.name + "/" + p.name)
def test_no_identity_setting_is_read_from_the_settings(path: Path) -> None:
    text = path.read_text(encoding="utf-8")
    assert re.findall(rf"(?<!\w)\.({'|'.join(IDENTITY_SETTINGS)})\b", text) == []


@pytest.mark.parametrize("path", DEFINITIONS, ids=lambda p: p.parent.name + "/" + p.name)
def test_no_condition_reads_a_secret(path: Path) -> None:
    # Actions rejects the secrets context in `if:`; the workflow wouldn't even start.
    conditions = [str(c) for c in _values(_load(path), "if")]
    assert [c for c in conditions if "secrets." in c] == []


def test_every_called_workflow_that_reads_secrets_receives_them() -> None:
    missing = []
    for path in WORKFLOWS.glob("*.yml"):
        for name, job in _load(path)["jobs"].items():
            callee = str(job.get("uses", ""))
            if not callee.startswith("./.github/workflows/"):
                continue
            wanted = set(re.findall(r"secrets\.(\w+)", (REPO / callee).read_text(encoding="utf-8")))
            given = job.get("secrets")
            if wanted and given != "inherit" and not wanted <= set(given or {}):
                missing.append(f"{path.name}:{name}")
    assert missing == []


def test_terraform_jobs_take_the_identity_settings_from_secrets() -> None:
    jobs = [
        (path.name, name, job)
        for path in WORKFLOWS.glob("*.yml")
        for name, job in _load(path)["jobs"].items()
        if any(s.get("uses") == "./.github/actions/terraform-setup" for s in job.get("steps", []))
    ]
    assert len(jobs) == 4
    for workflow, name, job in jobs:
        env = job.get("env") or {}
        # Plan and apply use them all; reading the outputs needs only the backend's.
        wanted = IDENTITY_SETTINGS if workflow == "terraform.yml" else BACKEND_SETTINGS
        assert {k: env.get(k) for k in wanted} == wanted, f"{workflow}:{name}"


@needs_bash
@pytest.mark.parametrize("key", list(IDENTITY_SETTINGS))
def test_settings_holding_an_identifier_are_refused(tmp_path: Path, key: str) -> None:
    # Exported settings would override the secrets and show in public logs.
    settings = json.dumps({key: "x"})
    code, _, _ = _run(EXPORT["run"], tmp_path, {"SETTINGS": settings, "VARS": "{}"}, {})
    assert code != 0
    assert (tmp_path / "github_env").read_text(encoding="utf-8") == ""


def _ids(mode: str, text: str, subscription: str = SUBSCRIPTION) -> Any:
    """Run subscription-ids.sh in ``mode`` on ``text``."""
    return subprocess.run(  # noqa: S603
        [str(BASH), "scripts/window/subscription-ids.sh", mode],
        cwd=REPO,
        env={**os.environ, "AZURE_SUBSCRIPTION_ID": subscription},
        input=text,
        capture_output=True,
        text=True,
        check=False,
    )


@needs_bash
def test_resource_ids_leave_a_job_without_the_subscription_and_get_it_back() -> None:
    ids = json.dumps({
        "server_id": f"/subscriptions/{SUBSCRIPTION}/resourceGroups/rg/providers/x/y/db",
        "inventory": [f"/subscriptions/{SUBSCRIPTION.lower()}/resourcegroups/rg/providers/x/y/z"],
    })  # fmt: skip
    hidden = _ids("hide", ids)
    assert hidden.returncode == 0
    assert SUBSCRIPTION.lower() not in hidden.stdout.lower()
    assert hidden.stdout.count("/subscriptions/<subscription>/") == 2
    restored = _ids("restore", hidden.stdout)
    assert restored.returncode == 0
    # Lower case, like every resource ID compared here, and the server ID maintain accepts.
    assert json.loads(restored.stdout) == json.loads(
        ids.replace(SUBSCRIPTION, SUBSCRIPTION.lower())
    )


@needs_bash
@pytest.mark.parametrize("subscription", ["", "not-a-guid", f"{SUBSCRIPTION}/.*"])
def test_without_a_subscription_id_nothing_is_rewritten(subscription: str) -> None:
    for mode in ("hide", "restore"):
        done = _ids(mode, "x", subscription)
        assert done.returncode != 0 and done.stdout == ""


# Each job output that can carry resource IDs, and the step that writes it.
CARRIERS = [
    ("window-context.yml", "read", "outputs"),
    ("terraform.yml", "apply", "outputs"),
    ("window-open.yml", "epoch", "outputs"),
    ("reaper.yml", "due", "inventory"),
    ("window-close.yml", "checkpoint-cut", "inventory"),
]


@pytest.mark.parametrize(("workflow", "job", "output"), CARRIERS)
def test_job_outputs_carrying_resource_ids_hide_the_subscription(
    workflow: str, job: str, output: str
) -> None:
    # Actions drops a job output that contains a secret ("may contain secret").
    definition = _load(WORKFLOWS / workflow)["jobs"][job]
    step_id = re.fullmatch(
        r"\$\{\{ steps\.([\w-]+)\.outputs\.\w+ \}\}", definition["outputs"][output]
    )
    assert step_id
    step = _step(definition["steps"], "id", step_id.group(1))
    assert re.search(r'subscription-ids\.sh"? hide', step["run"])
    assert step["env"]["AZURE_SUBSCRIPTION_ID"] == "${{ secrets.AZURE_SUBSCRIPTION_ID }}"


def _named(workflow: str, job: str, name: str) -> dict[str, Any]:
    steps = _load(WORKFLOWS / workflow)["jobs"][job]["steps"]
    return next(s for s in steps if name in (s.get("id"), s.get("name")))


@pytest.mark.parametrize(
    ("workflow", "job", "step"),
    [
        ("terraform.yml", "plan", "plan"),
        ("terraform.yml", "apply", "Immediately before the destroy, live = state = proof = plan"),
        ("window-close.yml", "checkpoint-cut", "live"),
        ("window-close.yml", "proof", "Record the proof"),
        ("maintain.yml", "maintain", "Maintain"),
    ],
)
def test_steps_using_resource_ids_restore_the_subscription(
    workflow: str, job: str, step: str
) -> None:
    found = _named(workflow, job, step)
    assert re.search(r'subscription-ids\.sh"? restore', found["run"])
    assert found["env"]["AZURE_SUBSCRIPTION_ID"] == "${{ secrets.AZURE_SUBSCRIPTION_ID }}"


LIVE_GROUP = f"/subscriptions/{SUBSCRIPTION.lower()}/resourceGroups/rg-spa-dev-uks"
LIVE_TAGS = {"window_epoch": AGE_EPOCH, "expires_at": "2026-01-01T00:00:00Z"}
LIVE_RESOURCES = json.dumps([
    {"id": f"{LIVE_GROUP}/providers/Microsoft.Web/sites/{name}", "tags": LIVE_TAGS}
    for name in ("a", "b")
])  # fmt: skip


@needs_bash
@needs_jq
def test_the_reaper_passes_on_the_live_inventory_without_the_subscription(tmp_path: Path) -> None:
    step = _step(_load(WORKFLOWS / "reaper.yml")["jobs"]["due"]["steps"], "id", "due")
    env = {"RG": "rg-spa-dev-uks", "AZURE_SUBSCRIPTION_ID": SUBSCRIPTION, "AZ_OUT": LIVE_RESOURCES}
    code, outputs, _ = _run(step["run"], tmp_path, env, {"az": AZ, "uv": "exit 0"})
    assert code == 0 and outputs["due"] == "true"
    assert json.loads(outputs["inventory"]) == [f"{HIDDEN}a", f"{HIDDEN}b"]


@needs_bash
@needs_jq
def test_the_close_compares_the_restored_state_inventory_with_the_live_one(tmp_path: Path) -> None:
    step = _named("window-close.yml", "checkpoint-cut", "live")
    state = {"inventory": [f"{HIDDEN}b", f"{HIDDEN}a"]}  # as the context job passes it on
    (tmp_path / "outputs.json").write_text(json.dumps(state), encoding="utf-8")
    env = {
        "RG": "rg-spa-dev-uks",
        "EPOCH": AGE_EPOCH,
        "AZURE_SUBSCRIPTION_ID": SUBSCRIPTION,
        "AZ_OUT": LIVE_RESOURCES,
    }
    # jq on Windows ends lines with CRLF, which the diff would see; the runner's jq doesn't.
    jq = f'set -o pipefail; "{Path(str(shutil.which("jq"))).as_posix()}" "$@" | tr -d "\\r"'
    code, outputs, shown = _run(step["run"], tmp_path, env, {"az": AZ, "jq": jq})
    assert code == 0, shown
    assert json.loads(outputs["inventory"]) == [f"{HIDDEN}a", f"{HIDDEN}b"]
