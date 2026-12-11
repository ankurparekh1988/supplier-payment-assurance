"""A deploy's plan deletes nothing: data lives in the database, queues and vault."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "window" / "plan_guard.py"


def _change(address: str, actions: list[str]) -> dict[str, Any]:
    return {"address": address, "type": address.split(".")[0], "change": {"actions": actions}}


def _run(tmp_path: Path, changes: list[dict[str, Any]]) -> int:
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"resource_changes": changes}))
    args = [sys.executable, str(SCRIPT), str(plan)]
    return subprocess.run(args, capture_output=True, check=False).returncode  # noqa: S603


def test_a_plan_may_create_and_update(tmp_path: Path) -> None:
    changes = [
        _change("azurerm_x.a", ["create"]),
        _change("azurerm_x.b", ["update"]),
        _change("azurerm_x.c", ["no-op"]),
        _change("azurerm_x.d", ["read"]),
    ]
    assert _run(tmp_path, changes) == 0


@pytest.mark.parametrize(
    "actions",
    [["delete"], ["delete", "create"], ["create", "delete"], ["forget"]],
    ids=["delete", "replace", "create before destroy", "forget"],
)
@pytest.mark.parametrize(
    "address",
    ["azurerm_postgresql_flexible_server.this", 'azurerm_container_app_job.this["worker"]'],
)
def test_a_plan_never_deletes_or_replaces(tmp_path: Path, address: str, actions: list[str]) -> None:
    changes = [_change("azurerm_x.ok", ["update"]), _change(address, actions)]
    assert _run(tmp_path, changes) == 1


def test_a_plan_is_required(tmp_path: Path) -> None:
    args = [sys.executable, str(SCRIPT)]
    assert subprocess.run(args, capture_output=True, check=False).returncode == 2  # noqa: S603
