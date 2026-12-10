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


def _error(address: str, summary: str | None = None) -> dict[str, object]:
    kind = "Job" if "container_app_job" in address else "Container App"
    text = summary if summary is not None else f'deleting {kind} (Job Name: "x"): {POLL}'
    diagnostic = {"summary": text, "address": address}
    return {"@level": "error", "type": "diagnostic", "diagnostic": diagnostic}


def _change(address: str, actions: list[str]) -> dict[str, object]:
    return {"address": address, "type": address.split(".")[2], "change": {"actions": actions}}


def _classify(
    tmp_path: Path, errors: list[object], changes: list[dict[str, object]], mode: str
) -> subprocess.CompletedProcess[str]:
    log, plan = tmp_path / "apply.jsonl", tmp_path / "plan.json"
    log.write_text("\n".join(e if isinstance(e, str) else json.dumps(e) for e in errors) + "\n")
    plan.write_text(json.dumps({"resource_changes": changes}))
    args = [sys.executable, str(SCRIPT), "classify", mode, str(log), str(plan)]
    return subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603


def test_a_destroy_falsely_failed_only_on_container_apps_deletes_may_retry(tmp_path: Path) -> None:
    errors: list[object] = ["Initializing the backend...", _error(JOB), _error(APP)]
    changes = [_change(JOB, ["delete"]), _change(APP, ["delete"])]
    result = _classify(tmp_path, errors, changes, "destroy")
    assert result.returncode == 0
    assert result.stdout.split("\n")[:2] == [JOB, APP]  # the failed addresses, for the record


@pytest.mark.parametrize(
    ("errors", "changes"),
    [
        ([], [_change(JOB, ["delete"])]),  # failed, but no error reported
        ([_error(JOB), _error(ADMIN, "deleting Administrator: AadAuthPrincipalDropFailed")], []),
        ([_error(ADMIN, f"deleting Administrator: {POLL}")], [_change(ADMIN, ["delete"])]),
        ([_error(JOB, f"creating Job: {POLL}")], [_change(JOB, ["delete"])]),  # not a delete
        ([_error(JOB)], [_change(APP, ["delete"])]),  # the plan never deleted it
    ],
    ids=["no error", "another error", "another type", "not a delete", "not in the plan"],
)
def test_anything_else_stops_a_destroy(
    tmp_path: Path, errors: list[object], changes: list[dict[str, object]]
) -> None:
    assert _classify(tmp_path, errors, changes, "destroy").returncode == 1


def test_an_activation_may_recreate_only_the_jobs_it_replaced(tmp_path: Path) -> None:
    replaced = [_change(JOB, ["delete", "create"])]
    assert _classify(tmp_path, [_error(JOB)], replaced, "replace").returncode == 0
    assert _classify(tmp_path, [_error(JOB)], [_change(JOB, ["delete"])], "replace").returncode == 1
    app_replaced = [_change(APP, ["delete", "create"])]
    assert _classify(tmp_path, [_error(APP)], app_replaced, "replace").returncode == 1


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
