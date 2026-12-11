"""Hosted workflow steps run as written, with az and the report stubbed: what they conclude."""

import itertools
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
    assert login["with"]["client-id"] == "${{ vars.AZURE_CLIENT_ID_MIGRATE }}"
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
def test_activation_began_when_the_api_got_its_ingress(tmp_path: Path) -> None:
    # Jobs keep their triggers from creation, so only the API's ingress marks activation.
    api = _app("2026-12-14T15:00:20.1234567+00:00")
    jobs = [_job("2026-12-14T09:00:05Z"), _job("2026-12-14T16:00:00Z", trigger="Manual")]
    assert _since(tmp_path, api, jobs) == (0, "2026-12-14T15:00:20Z")
    quiet = _app("2026-12-14T13:00:00Z", ingress=False)
    assert _since(tmp_path, quiet, [_job("2026-12-14T15:00:05Z")]) == (0, "")


@needs_jq
@pytest.mark.parametrize("at", [None, "2026-12-14T16:00:05+01:00", "yesterday"])
def test_an_unreadable_change_time_gives_no_activation_time(tmp_path: Path, at: Any) -> None:
    code, since = _since(tmp_path, _app(at), [_job("2026-12-14T15:00:20Z")])
    assert code != 0 or since == ""


@pytest.mark.parametrize(
    "name", ["cost-report", "nonterminal-check", "window-context", "window-open"]
)
def test_a_window_is_active_while_the_api_has_ingress(name: str) -> None:
    # Jobs are always scheduled; reading their triggers would call every window active.
    text = (REPO / ".github" / "workflows" / f"{name}.yml").read_text(encoding="utf-8")
    assert "triggerType" not in text
    assert "ingress" in text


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


# A script path run as a command, not handed to bash or source: it needs its execute bit.
_DIRECT_SCRIPT = re.compile(r"(?:^|[\s;&|(\"])(?<!bash )(?<!source )((?:\./)?scripts/[\w./-]+\.sh)")


def _scripts_run_directly() -> set[str]:
    """Every repository script a workflow or action step runs as a command."""
    found: set[str] = set()
    files = [*WORKFLOWS.glob("*.yml"), *(REPO / ".github" / "actions").glob("*/action.yml")]
    for path in files:
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.lstrip().startswith("#"):
                continue
            found |= {m.removeprefix("./") for m in _DIRECT_SCRIPT.findall(line)}
    return found


def test_every_script_a_workflow_runs_directly_is_committed_executable() -> None:
    direct = _scripts_run_directly()
    assert "scripts/terraform.sh" in direct  # the scan sees the known direct call
    listed = subprocess.run(  # noqa: S603
        ["git", "ls-files", "-s", "--", *sorted(direct)],  # noqa: S607
        cwd=REPO,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.splitlines()
    modes = {line.split("\t")[1]: line.split()[0] for line in listed}
    assert set(modes) == direct  # every one is tracked
    assert {path for path, mode in modes.items() if mode != "100755"} == set()


# --- window-open import: the imported digest is confirmed from the artifact's metadata ---------

# The Azure CLI as it answers: `acr manifest show` returns the manifest body, which has no
# `digest` field (so `--query digest` prints nothing); `show-metadata` carries the digest.
_ACR = """
case "$1 $2 $3" in
  "acr import "*) exit 0 ;;
  "acr manifest show-metadata") echo "$DIGEST" ;;
  "acr manifest show") echo "" ;;
  *) echo "unexpected az $*" >&2; exit 9 ;;
esac
"""


@needs_bash
def test_the_import_confirms_the_digest_the_registry_actually_reports(tmp_path: Path) -> None:
    steps = _load(WORKFLOWS / "window-open.yml")["jobs"]["import"]["steps"]
    script = _step(steps, "name", "Import the image by digest, then confirm it")["run"]
    digest = "sha256:" + "a" * 64
    env = {
        "OUTPUTS": '{"registry_name": "acrspa"}',
        "DIGEST": digest,
        "GH_TOKEN": "token",
        "IMAGE": "ghcr.io/owner/supplier-payment-assurance",
        "GITHUB_ACTOR": "actor",
    }
    code, _, _ = _run(script, tmp_path, env, {"az": _ACR})
    assert code == 0
    # A different digest in the registry still refuses.
    wrong = _ACR.replace('echo "$DIGEST"', 'echo "sha256:' + "b" * 64 + '"')
    code, _, shown = _run(script, tmp_path, env, {"az": wrong})
    assert code == 1 and "doesn't match" in shown


# --- one owner approval per dispatched run --------------------------------------------------

_DISPATCHED = ("window-open.yml", "window-close.yml", "teardown.yml", "maintain.yml")


def _needs(job: dict[str, Any]) -> list[str]:
    needs = job.get("needs") or []
    return [needs] if isinstance(needs, str) else list(needs)


def _ancestors(jobs: dict[str, Any], name: str) -> set[str]:
    """Every job upstream of ``name``."""
    found: set[str] = set()
    pending = _needs(jobs[name])
    while pending:
        upstream = pending.pop()
        if upstream not in found:
            found.add(upstream)
            pending.extend(_needs(jobs[upstream]))
    return found


@pytest.mark.parametrize("workflow", _DISPATCHED)
def test_a_dispatched_run_waits_for_one_approval_then_runs(workflow: str) -> None:
    jobs = _load(WORKFLOWS / workflow)["jobs"]
    gated = [name for name, job in jobs.items() if job.get("environment") == "dev-approve"]
    assert gated == ["approve"]
    assert _needs(jobs["approve"]) == [] and "if" not in jobs["approve"]
    # Everything else, applies included, follows that single approval.
    unapproved = [n for n in jobs if n != "approve" and "approve" not in _ancestors(jobs, n)]
    assert unapproved == []


def test_only_the_approve_jobs_wait_for_the_owner() -> None:
    for path in WORKFLOWS.glob("*.yml"):
        for name, job in _load(path)["jobs"].items():
            if job.get("environment") == "dev-approve":
                assert path.name in _DISPATCHED and name == "approve", f"{path.name}:{name}"


# --- the simplified hosted lifecycle: no checkpoint, restore or proof --------------------------

_OPEN_ORDER = [
    "approve", "verify", "epoch", "gate", "base", "import", "apps", "provision",
    "start-state", "startup", "open", "api-login", "activate-gate", "activate",
]  # fmt: skip
_DR = re.compile(
    r"checkpoint_store|select_proof|restore-verif|record-verified|scripts\.window\.phase"
)


def test_the_open_is_one_approved_chain_with_no_disaster_recovery() -> None:
    text = (WORKFLOWS / "window-open.yml").read_text(encoding="utf-8")
    jobs = _load(WORKFLOWS / "window-open.yml")["jobs"]
    assert list(jobs) == _OPEN_ORDER
    # Each job follows the one before it, so the order is the run's order.
    for before, after in itertools.pairwise(_OPEN_ORDER):
        assert before in _needs(jobs[after]), after
    assert not _DR.search(text)
    assert "first_window" not in text


def test_the_close_switches_off_then_destroys() -> None:
    jobs = _load(WORKFLOWS / "window-close.yml")["jobs"]
    assert list(jobs) == ["approve", "context", "deactivate", "destroy"]
    assert jobs["deactivate"]["with"]["stage"] == "deactivate"
    assert jobs["destroy"]["with"]["destroy"] is True
    assert "deactivate" in _needs(jobs["destroy"])


@pytest.mark.parametrize(
    "workflow", ["terraform.yml", "reaper.yml", "teardown.yml", "window-close.yml"]
)
def test_no_destroy_waits_for_a_checkpoint_proof(workflow: str) -> None:
    assert not _DR.search((WORKFLOWS / workflow).read_text(encoding="utf-8"))


@needs_bash
def test_the_start_migrates_then_begins_with_no_resume_branch(tmp_path: Path) -> None:
    # A re-run is supported only before runtime logins are enabled: provisioning refuses an
    # enabled one, so a later failure is closed and redeployed, not resumed past OPEN.
    calls = tmp_path / "calls"
    jobs = _load(WORKFLOWS / "window-open.yml")["jobs"]
    script = _step(jobs["start-state"]["steps"], "id", "begin")["run"].replace(
        "source scripts/window/db.sh migrator", ": db.sh migrator"
    )
    stubs = {"uv": f'echo "$*" >> "{calls.as_posix()}"'}
    code, _, _ = _run(script, tmp_path, {"OUTPUTS": "{}", "EPOCH": "E1"}, stubs)
    assert code == 0
    ran = calls.read_text(encoding="utf-8").splitlines()
    assert [c.split(" -m ")[-1] for c in ran] == [
        "spa.db.migrate upgrade head",
        "spa.db.window begin-restore --epoch E1",
    ]
    assert "outputs" not in jobs["start-state"]
    assert jobs["startup"]["if"] == "${{ !cancelled() && needs.start-state.result == 'success' }}"


# --- R136-04: the reaper's expiry fails closed ------------------------------------------------


@needs_bash
@pytest.mark.parametrize(
    ("expires_at", "code", "due"),
    [
        ("2000-01-01T00:00:00Z", 0, "true"),
        ("2999-01-01T00:00:00Z", 0, "false"),
        ("not-a-date", 1, None),
        ("2026-13-45T99:99:99Z", 1, None),
    ],
)
def test_the_reaper_destroys_only_a_window_that_has_validly_expired(
    tmp_path: Path, expires_at: str, code: int, due: str | None
) -> None:
    resource = {
        "id": "/subscriptions/s/resourceGroups/rg/providers/x/y/z",
        "tags": {"window_epoch": "E1", "expires_at": expires_at},
    }
    stubs = {"az": f"echo '{json.dumps([resource])}'"}
    steps = _load(WORKFLOWS / "reaper.yml")["jobs"]["due"]["steps"]
    result, outputs, _ = _run(_step(steps, "id", "due")["run"], tmp_path, {"RG": "rg"}, stubs)
    assert result == code
    assert outputs.get("due") == due


# --- R136-05: no empty digest, and teardown refuses an active window -------------------------

_QUOTED_DIGEST = '"image_digest": "${{ needs.context.outputs.digest }}"'


@pytest.mark.parametrize("workflow", ["teardown.yml", "reaper.yml", "window-close.yml"])
def test_a_window_without_apps_passes_a_null_digest(workflow: str) -> None:
    text = (WORKFLOWS / workflow).read_text(encoding="utf-8")
    assert _QUOTED_DIGEST not in text
    digest = "needs.context.outputs.digest"
    assert f"{digest} && format('\"{{0}}\"', {digest}) || 'null'" in text


@needs_bash
@pytest.mark.parametrize(("active", "code"), [("false", 0), ("true", 1), ("", 1)])
def test_teardown_refuses_anything_but_an_inactive_window(
    tmp_path: Path, active: str, code: int
) -> None:
    jobs = _load(WORKFLOWS / "teardown.yml")["jobs"]
    assert "inactive" in _needs(jobs["destroy"])
    script = jobs["inactive"]["steps"][0]["run"]
    result, _, shown = _run(script, tmp_path, {"ACTIVE": active}, {})
    assert result == code
    if code:
        assert "window-close" in shown


# --- identities with no Azure role sign in at tenant level ----------------------------------

_NO_SUBSCRIPTION = ("AZURE_CLIENT_ID_MIGRATE", "AZURE_CLIENT_ID_CHECKPOINT")


def test_identities_without_a_subscription_role_sign_in_at_tenant_level() -> None:
    # The migrator only needs a database token; azure/login fails without a subscription
    # unless it's told none is expected.
    found = []
    for path in WORKFLOWS.glob("*.yml"):
        for name, job in _load(path)["jobs"].items():
            for step in job.get("steps", []):
                if not str(step.get("uses", "")).startswith("azure/login@"):
                    continue
                inputs = step.get("with", {})
                if any(i in str(inputs.get("client-id")) for i in _NO_SUBSCRIPTION):
                    found.append(f"{path.name}:{name}")
                    assert inputs.get("allow-no-subscriptions") is True, f"{path.name}:{name}"
                    assert "subscription-id" not in inputs, f"{path.name}:{name}"
    assert len(found) == 4


def _terraform_steps(job: str) -> list[dict[str, Any]]:
    return list(_load(WORKFLOWS / "terraform.yml")["jobs"][job]["steps"])


def _in_order(run: str, parts: list[str]) -> bool:
    at = [run.index(p) for p in parts]
    return at == sorted(at)


@pytest.mark.parametrize("workflow", sorted(p.name for p in WORKFLOWS.glob("*.yml")))
def test_every_workflow_runs_steps_with_pipefail(workflow: str) -> None:
    # Without "shell: bash", Actions runs "bash -e" with no pipefail: a failed command piped
    # into a succeeding one would pass.
    assert _load(WORKFLOWS / workflow).get("defaults", {}).get("run", {}).get("shell") == "bash"


@needs_bash
def test_a_failed_apply_fails_its_step_though_its_log_filter_succeeds(tmp_path: Path) -> None:
    run = _step(_terraform_steps("apply"), "id", "apply")["run"]
    stub = """echo '{"@level":"error","@message":"Error: boom","type":"diagnostic"}'; exit 1"""
    code, _, out = _run(
        run.replace("scripts/terraform.sh", "tf_stub"),
        tmp_path,
        {"DEPLOYMENT": "platform"},
        {"tf_stub": stub},
    )
    assert code == 1
    assert "Error: boom" in out
    assert "boom" in (tmp_path / "apply.jsonl").read_text(encoding="utf-8")


def test_a_destroy_drops_the_database_admin_only_after_proving_it_is_this_windows() -> None:
    # Deleting the server removes its admin and every role. Removing the admin first fails
    # while it still owns the roles it created.
    run = _step(_terraform_steps("plan"), "id", "plan")["run"]
    assert "azurerm_postgresql_flexible_server_active_directory_administrator.deploy" in run
    assert _in_order(
        run,
        [
            'if [[ "$DESTROY" == "true" ]]',
            "live-inventory.sh",
            "diff ",
            "show -json",
            "state rm",
            'scripts/terraform.sh "$DEPLOYMENT" "${args[@]}"',
        ],
    )


def test_a_destroy_retries_once_within_its_proved_inventory_and_checks_it_finished() -> None:
    steps = _terraform_steps("apply")
    apply = _step(steps, "id", "apply")
    assert "inputs.destroy" in apply["continue-on-error"]
    retry = steps[steps.index(apply) + 1]
    assert retry["if"] == "${{ inputs.destroy && steps.apply.outcome == 'failure' }}"
    assert _in_order(
        retry["run"],
        [
            "false_delete.py classify destroy",
            "plan -destroy",
            "live-inventory.sh",
            "comm -13",  # nothing outside the inventory proved before the first pass
            "plan_guard.py destroy",
            "SECOND_PLAN=",
            "apply -input=false",
            "after.txt",  # read again: nothing of the window is left
        ],
    )


def test_an_activation_or_switch_off_recreates_only_the_falsely_failed_jobs() -> None:
    steps = _terraform_steps("apply")
    apply = _step(steps, "id", "apply")
    assert "activate" in apply["continue-on-error"] and "deactivate" in apply["continue-on-error"]
    recover = steps[steps.index(apply) + 2]
    assert "steps.apply.outcome == 'failure'" in recover["if"]
    assert "!inputs.destroy" in recover["if"]
    assert _in_order(
        recover["run"],
        [
            "false_delete.py classify replace",
            "-target=",
            "false_delete.py confine",
            "plan_guard.py ordinary",
            "expires",  # still in time, with a fresh cost gate, just before the apply
            "GATE_AT",
            "SECOND_PLAN=",
            "apply -input=false",
            "false_delete.py intended",  # then the actual state, read live
            "comm -23",
            "RECOVERY=recreated-jobs",
        ],
    )


_MANIFEST_STUBS = {
    "terraform": (
        """case "$1" in state) echo '{"lineage":"l","serial":3}';; output) echo "{}";; """
        """version) echo '{"terraform_version":"1.16.4","provider_selections":{}}';; esac"""
    ),
    # Keeps the uploaded manifest where the test can read it.
    "az": 'while [[ $# -gt 0 ]]; do [[ "$1" == --file ]] && cp "$2" "$UPLOADED"; shift; done',
}


def _manifest(tmp_path: Path, env: dict[str, str]) -> dict[str, Any]:
    work = tmp_path / "deployment"
    work.mkdir()
    (work / ".terraform.lock.hcl").write_text("lock", encoding="utf-8")
    (tmp_path / "tf.plan").write_text("first", encoding="utf-8")
    (tmp_path / "tf2.plan").write_text("second", encoding="utf-8")
    writer = (REPO / "scripts" / "window" / "release-manifest.sh").as_posix()
    script = f'cd "{work.as_posix()}" && bash "{writer}" platform destroy "$RUNNER_TEMP/tf.plan" e1'
    base = {
        "VARS_JSON": "{}",
        "TERRAFORM_SETTINGS": "{}",
        "TF_STATE_STORAGE_ACCOUNT": "st",
        "TF_STATE_CONTAINER": "tfstate",
        "GITHUB_WORKSPACE": REPO.as_posix(),
        "GITHUB_SHA": "abc",
        "GITHUB_WORKFLOW_REF": "w",
        "GITHUB_SERVER_URL": "https://github.com",
        "GITHUB_REPOSITORY": "o/r",
        "GITHUB_RUN_ID": "1",
        "GITHUB_RUN_ATTEMPT": "1",
        "APPROVAL_ENVIRONMENT": "dev-infra",
        "UPLOADED": (tmp_path / "uploaded.json").as_posix(),
    }
    code, _, out = _run(script, tmp_path, base | env, _MANIFEST_STUBS)
    assert code == 0, out
    return dict(json.loads((tmp_path / "uploaded.json").read_text(encoding="utf-8")))


@needs_bash
def test_a_manifest_without_recovery_says_so(tmp_path: Path) -> None:
    assert _manifest(tmp_path, {})["recovery"] is None


@needs_bash
def test_a_manifest_records_the_failed_first_apply_and_what_the_second_pass_did(
    tmp_path: Path,
) -> None:
    env = {
        "RECOVERY": "applied",
        "SECOND_PLAN": (tmp_path / "tf2.plan").as_posix(),
        "VERIFIED_EMPTY_AT": "2026-12-10T23:00:00Z",
    }
    manifest = _manifest(tmp_path, env)
    first = manifest["plan_hash"]
    assert manifest["recovery"] == {
        "first_apply": "failed: azurerm false delete failure",
        "outcome": "applied",
        "second_plan_hash": manifest["recovery"]["second_plan_hash"],
        "verified_empty_at": "2026-12-10T23:00:00Z",
    }
    assert manifest["recovery"]["second_plan_hash"] not in (None, first)


@needs_bash
def test_a_manifest_records_a_second_pass_that_found_nothing_live(tmp_path: Path) -> None:
    env = {"RECOVERY": "nothing-live", "VERIFIED_EMPTY_AT": "2026-12-10T23:00:00Z"}
    recovery = _manifest(tmp_path, env)["recovery"]
    assert recovery["outcome"] == "nothing-live"
    assert recovery["second_plan_hash"] is None  # nothing applied; state may still be stale


def test_each_recovery_step_reports_its_outcome_to_the_manifest() -> None:
    steps = _terraform_steps("apply")
    apply = _step(steps, "id", "apply")
    destroy, jobs = steps[steps.index(apply) + 1]["run"], steps[steps.index(apply) + 2]["run"]
    for outcome in ("RECOVERY=nothing-live", "RECOVERY=applied", "VERIFIED_EMPTY_AT="):
        assert outcome in destroy
    assert "RECOVERY=recreated-jobs" in jobs
