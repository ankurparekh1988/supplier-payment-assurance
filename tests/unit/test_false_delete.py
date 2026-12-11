"""A failed apply gets its one more pass only for azurerm's false Container Apps delete failure."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "window" / "false_delete.py"
POLL = (
    "polling after Delete: internal-error: "
    'polling support for the Content-Type "" was not implemented: <nil>'
)
JOB = 'module.platform.azurerm_container_app_job.this["worker"]'
APP = "module.platform.azurerm_container_app.api[0]"
ADMIN = "module.platform.azurerm_postgresql_flexible_server_active_directory_administrator.deploy"


NAMES = {JOB: "caj-spa-worker", APP: "ca-spa-api", ADMIN: "admin"}


def _error(address: str, summary: str | None = None, name: str | None = None) -> dict[str, object]:
    # As `terraform apply -json` reports azurerm's error: the name in the text, no address.
    kind = "Job" if "container_app_job" in address else "Container App"
    named = f'{kind} Name: "{name or NAMES[address]}"'
    scope = 'Subscription: "s"\nResource Group Name: "rg"'
    text = summary or f"deleting {kind} ({scope}\n{named}): {POLL}"
    diagnostic = {"severity": "error", "summary": text, "detail": text}
    return {"@level": "error", "type": "diagnostic", "diagnostic": diagnostic}


def _errored(address: str) -> dict[str, object]:
    # Terraform's own record of which resource's delete failed.
    hook = {"resource": {"addr": address}, "action": "delete", "elapsed_seconds": 16}
    return {"@level": "info", "type": "apply_errored", "hook": hook}


def _failed(address: str) -> list[object]:
    return [_errored(address), _error(address)]


def _change(address: str, actions: list[str]) -> dict[str, object]:
    change = {"actions": actions, "before": {"name": NAMES[address]}}
    return {"address": address, "type": address.split(".")[2], "change": change}


def _classify(
    tmp_path: Path, errors: list[object], changes: list[dict[str, object]], mode: str
) -> subprocess.CompletedProcess[str]:
    log, plan = tmp_path / "apply.jsonl", tmp_path / "plan.json"
    log.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in errors) + "\n")
    plan.write_text(json.dumps({"resource_changes": changes}))
    args = [sys.executable, str(SCRIPT), "classify", mode, str(log), str(plan)]
    return subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603


def test_a_destroy_falsely_failed_only_on_container_apps_deletes_may_retry(tmp_path: Path) -> None:
    errors: list[object] = ["Initializing the backend...", *_failed(JOB), *_failed(APP)]
    changes = [_change(JOB, ["delete"]), _change(APP, ["delete"])]
    result = _classify(tmp_path, errors, changes, "destroy")
    assert result.returncode == 0, result.stderr
    assert result.stdout.split("\n")[:2] == [JOB, APP]  # the failed addresses, for the record


BOTH = [_change(JOB, ["delete"]), _change(APP, ["delete"])]


@pytest.mark.parametrize(
    ("errors", "changes"),
    [
        ([], [_change(JOB, ["delete"])]),  # failed, but no error reported
        (
            [*_failed(JOB), _errored(ADMIN), _error(ADMIN, "deleting Administrator: dropped")],
            [_change(JOB, ["delete"]), _change(ADMIN, ["delete"])],
        ),
        ([_errored(ADMIN), _error(ADMIN, f"deleting Administrator: {POLL}")], BOTH),
        ([_errored(JOB), _error(JOB, f'creating Job (Job Name: "caj-spa-worker"): {POLL}')], BOTH),
        (_failed(JOB), [_change(APP, ["delete"])]),  # the plan never deleted it
        ([_errored(JOB), _error(JOB, name="caj-spa-other")], BOTH),  # names another job
        ([_error(JOB)], BOTH),  # Terraform never reported that delete failing
        ([*_failed(JOB), _errored(APP)], BOTH),  # another delete failed without an error
    ],
    ids=[
        "no error",
        "another error",
        "another type",
        "not a delete",
        "not in the plan",
        "another name",
        "unreported",
        "silent failure",
    ],
)
def test_anything_else_stops_a_destroy(
    tmp_path: Path, errors: list[object], changes: list[dict[str, object]]
) -> None:
    assert _classify(tmp_path, errors, changes, "destroy").returncode == 1


def test_an_activation_may_recreate_only_the_jobs_it_replaced(tmp_path: Path) -> None:
    replaced = [_change(JOB, ["delete", "create"])]
    assert _classify(tmp_path, _failed(JOB), replaced, "replace").returncode == 0
    assert _classify(tmp_path, _failed(JOB), [_change(JOB, ["delete"])], "replace").returncode == 1
    app_replaced = [_change(APP, ["delete", "create"])]
    assert _classify(tmp_path, _failed(APP), app_replaced, "replace").returncode == 1


def _confine(tmp_path: Path, changes: list[dict[str, object]]) -> int:
    plan, targets = tmp_path / "plan2.json", tmp_path / "targets.txt"
    plan.write_text(json.dumps({"resource_changes": changes}))
    targets.write_text(JOB + "\n")
    args = [sys.executable, str(SCRIPT), "confine", str(plan), str(targets)]
    return subprocess.run(args, capture_output=True, check=False).returncode  # noqa: S603


def test_the_recovery_plan_only_recreates_those_jobs(tmp_path: Path) -> None:
    assert _confine(tmp_path, [_change(JOB, ["create"]), _change(APP, ["no-op"])]) == 0
    assert _confine(tmp_path, [_change(JOB, ["create"]), _change(APP, ["update"])]) == 1
    assert _confine(tmp_path, [_change(JOB, ["delete", "create"])]) == 1
    assert _confine(tmp_path, []) == 1  # nothing to recreate is not a recovery


def _after(address: str, after: dict[str, object]) -> dict[str, object]:
    return {"address": address, "type": address.split(".")[2], "change": {"after": after}}


def test_the_intended_state_is_each_jobs_trigger_the_apis_ingress_and_each_alert(
    tmp_path: Path,
) -> None:
    plan = tmp_path / "plan.json"
    jobs = "module.platform.azurerm_container_app_job.this"
    changes = [
        _after(f'{jobs}["worker"]', {"name": "caj-w", "event_trigger_config": [{}]}),
        _after(f'{jobs}["daily"]', {"name": "caj-d", "schedule_trigger_config": [{}]}),
        _after(f'{jobs}["startup"]', {"name": "caj-s", "manual_trigger_config": [{}]}),
        _after(APP, {"name": "ca-api", "ingress": [{"external_enabled": True}]}),
        _after("module.platform.azurerm_container_app.other[0]", {"name": "ca-x", "ingress": []}),
        _after("module.platform.azurerm_monitor_metric_alert.failed_sweep[0]", {"name": "al"}),
    ]
    plan.write_text(json.dumps({"resource_changes": changes}))
    args = [sys.executable, str(SCRIPT), "intended", str(plan)]
    out = subprocess.run(args, capture_output=True, text=True, check=True).stdout  # noqa: S603
    assert sorted(out.split("\n")[:-1]) == [
        "alert al",
        "ingress ca-api external",
        "ingress ca-x none",
        "job caj-d Schedule",
        "job caj-s Manual",
        "job caj-w Event",
    ]
