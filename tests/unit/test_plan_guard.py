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


GROUP = "/subscriptions/s1/resourceGroups/rg-spa-dev-uks/"


def _deleting(address: str, resource_id: str, actions: list[str] | None = None) -> dict[str, Any]:
    change = {"actions": actions or ["delete"], "before": {"id": resource_id}}
    return {"address": address, "type": address.split(".")[0], "change": change}


def _destroy(tmp_path: Path, changes: list[dict[str, Any]]) -> int:
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"resource_changes": changes}))
    args = [sys.executable, str(SCRIPT), str(plan), "--destroy-within", GROUP]
    return subprocess.run(args, capture_output=True, check=False).returncode  # noqa: S603


def test_a_teardown_may_delete_only_inside_its_group(tmp_path: Path) -> None:
    inside = [
        _deleting("azurerm_x.a", GROUP.upper() + "providers/Microsoft.App/jobs/caj-spa-worker"),
        _deleting("azurerm_x.b", GROUP + "providers/Microsoft.KeyVault/vaults/kv/secrets/s"),
        _deleting("random_string.suffix", "x1y2z3"),  # state only
    ]
    assert _destroy(tmp_path, inside) == 0
    other_group = "/subscriptions/s1/resourceGroups/rg-other/providers/Microsoft.App/jobs/j"
    assert _destroy(tmp_path, [*inside, _deleting("azurerm_x.c", other_group)]) == 1
    the_group = _deleting("azurerm_resource_group.g", GROUP.rstrip("/"))
    assert _destroy(tmp_path, [*inside, the_group]) == 1  # never the group itself
    created = _deleting("azurerm_x.d", GROUP + "providers/x/y/z", ["create"])
    assert _destroy(tmp_path, [*inside, created]) == 1
