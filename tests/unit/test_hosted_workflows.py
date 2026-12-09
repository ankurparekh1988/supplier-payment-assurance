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


def _load(path: Path) -> dict[str, Any]:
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


def _report(tmp_path: Path, mode: str) -> tuple[int, dict[str, str], str]:
    stub = """out="$RUNNER_TEMP/cost"; mkdir -p "$out"
case "$STUB_MODE" in
  crash) exit 3 ;;
  failed)
    echo '{"failed": "throttled", "http_status": 429, "may_open": false, "live": false}' \\
      > "$out/status.json"
    echo "UNKNOWN: throttled" > "$out/cost-report.md"; exit 2 ;;
  ok)
    echo '{"stop": false, "may_open": true, "live": false, "reported_at": "t"}' > "$out/status.json"
    echo "{}" > "$out/ledger.json"; echo "report" > "$out/cost-report.md"; exit 0 ;;
  stop)
    echo '{"stop": true, "may_open": false, "live": true, "reported_at": "t"}' > "$out/status.json"
    echo "{}" > "$out/ledger.json"; echo "report" > "$out/cost-report.md"; exit 1 ;;
esac"""
    return _run(REPORT["run"], tmp_path, REPORT_ENV | {"STUB_MODE": mode}, {"python3": stub})


@needs_bash
@pytest.mark.parametrize(
    ("mode", "code", "expected"),
    [
        ("crash", 3, {"stop": "", "may_open": "false", "live": ""}),
        ("failed", 2, {"stop": "", "may_open": "false", "live": "false"}),
        ("ok", 0, {"stop": "false", "may_open": "true", "live": "false", "ledger": "written"}),
        ("stop", 1, {"stop": "true", "may_open": "false", "live": "true", "ledger": "written"}),
    ],
)
def test_the_report_step_states_what_it_knows(
    tmp_path: Path, mode: str, code: int, expected: dict[str, str]
) -> None:
    exit_code, outputs, shown = _report(tmp_path, mode)
    assert exit_code == code
    assert {k: outputs.get(k) for k in expected} == expected
    if mode in ("crash", "failed"):
        assert "ledger" not in outputs  # the last valid ledger stays the newest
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
