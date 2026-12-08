"""A destroy plan deletes exactly the proved inventory, and nothing outside it."""

import json
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "window" / "destroy_scope.py"
RG = "/subscriptions/s/resourceGroups/rg-spa-dev-uks/providers"
INVENTORY = [f"{RG}/Microsoft.Storage/storageAccounts/st1", f"{RG}/Microsoft.KeyVault/vaults/kv1"]


def _check(tmp_path: Path, deleted: list[str], other: list[str] | None = None) -> int:
    changes = [
        {"address": f"r{i}", "change": {"actions": ["delete"], "before": {"id": r}}}
        for i, r in enumerate(deleted)
    ]
    changes += (
        [{"address": "u", "change": {"actions": other, "before": {"id": INVENTORY[0]}}}]
        if other
        else []
    )
    plan, inventory = tmp_path / "plan.json", tmp_path / "inventory.txt"
    plan.write_text(json.dumps({"resource_changes": changes}))
    inventory.write_text("\n".join(r.upper() for r in INVENTORY) + "\n")  # case doesn't matter
    return subprocess.run(  # noqa: S603 - fixed interpreter and script
        [sys.executable, str(SCRIPT), str(plan), str(inventory)], capture_output=True, check=False
    ).returncode


def test_the_inventory_and_its_children_may_be_deleted(tmp_path: Path) -> None:
    children = [
        f"{INVENTORY[0]}/queueServices/default/queues/spa-work",
        f"{INVENTORY[1]}/providers/Microsoft.Authorization/roleAssignments/g",
    ]
    assert _check(tmp_path, INVENTORY + children) == 0


@pytest.mark.parametrize(
    ("deleted", "other"),
    [
        (INVENTORY[:1], None),  # leaves an inventoried resource behind
        ([*INVENTORY, f"{RG}/Microsoft.Sql/servers/other"], None),  # deletes beyond it
        ([*INVENTORY, "/subscriptions/s/resourceGroups/rg-other/providers/A/b/c/d/e"], None),
        (INVENTORY, ["update"]),  # a destroy plan that also changes something
        ([], None),
    ],
)
def test_anything_else_refuses(tmp_path: Path, deleted: list[str], other: list[str] | None) -> None:
    assert _check(tmp_path, deleted, other) == 1
