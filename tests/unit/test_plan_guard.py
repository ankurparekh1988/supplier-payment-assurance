"""Plans delete only what a proof covers: ordinary plans delete nothing, destroys exactly it."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "window" / "plan_guard.py"
EPOCH = "019b0000-0000-7000-8000-000000000001"
RG = "/subscriptions/s/resourceGroups/rg-spa-dev-uks/providers"
INVENTORY = [f"{RG}/Microsoft.Storage/storageAccounts/st1", f"{RG}/Microsoft.KeyVault/vaults/kv1"]
CHILDREN = [
    f"{INVENTORY[0]}/queueServices/default/queues/spa-work",
    f"{INVENTORY[1]}/providers/Microsoft.Authorization/roleAssignments/g",
]


def _change(
    address: str, actions: list[str], resource_id: str, epoch: str | None = EPOCH
) -> dict[str, Any]:
    before: dict[str, Any] = {"id": resource_id}
    if resource_id.count("/") == 8:  # top level: tagged with its window
        before["tags"] = {} if epoch is None else {"window_epoch": epoch}
    return {
        "address": address,
        "type": address.split(".")[0],
        "change": {"actions": actions, "before": before},
    }


def _run(tmp_path: Path, mode: str, changes: list[dict[str, Any]]) -> int:
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps({"resource_changes": changes}))
    args = [sys.executable, str(SCRIPT), mode, str(plan)]
    if mode == "destroy":
        inventory = tmp_path / "inventory.txt"
        inventory.write_text("\n".join(r.upper() for r in INVENTORY) + "\n")  # case doesn't matter
        args += [str(inventory), "--epoch", EPOCH]
    return subprocess.run(args, capture_output=True, check=False).returncode  # noqa: S603


def _deletes(ids: list[str], epoch: str | None = EPOCH) -> list[dict[str, Any]]:
    return [_change(f"azurerm_x.r{i}", ["delete"], r, epoch) for i, r in enumerate(ids)]


def test_a_destroy_of_the_inventory_its_children_and_the_name_suffix_holds(tmp_path: Path) -> None:
    changes = [
        *_deletes(INVENTORY + CHILDREN),
        _change("random_string.suffix", ["delete"], "x1y2z3"),
    ]
    assert _run(tmp_path, "destroy", changes) == 0


@pytest.mark.parametrize(
    "changes",
    [
        pytest.param(_deletes(INVENTORY[:1]), id="partial: leaves an inventoried resource"),
        pytest.param(_deletes([*INVENTORY, f"{RG}/Microsoft.Sql/servers/other"]), id="beyond it"),
        pytest.param(
            _deletes([*INVENTORY, "/subscriptions/s/resourceGroups/rg-other/providers/A/b/c"]),
            id="another group",
        ),
        pytest.param(
            _deletes(
                [*INVENTORY, "/subscriptions/t/resourceGroups/rg-spa-dev-uks/providers/A/b/c"]
            ),
            id="another subscription",
        ),
        pytest.param(
            _deletes([*INVENTORY, "/subscriptions/s/resourceGroups/rg-spa-dev-uks"]),
            id="the resource group",
        ),
        pytest.param(
            [
                *_deletes(INVENTORY),
                _change(
                    "azurerm_key_vault_secret.k",
                    ["delete"],
                    "https://kv1.vault.azure.net/secrets/k",
                ),
            ],
            id="an unknown non-ARM id",
        ),
        pytest.param(
            [*_deletes(INVENTORY), _change("azurerm_x.n", ["delete"], "")], id="no id at all"
        ),
        pytest.param(
            _deletes(INVENTORY, epoch="019b0000-0000-7000-8000-000000000002"),
            id="same ids, other epoch",
        ),
        pytest.param(_deletes(INVENTORY, epoch=None), id="untagged"),
        pytest.param(
            [*_deletes(INVENTORY), _change("azurerm_x.u", ["update"], INVENTORY[0])],
            id="also changes something",
        ),
        pytest.param([], id="deletes nothing"),
    ],
)
def test_any_other_destroy_refuses(tmp_path: Path, changes: list[dict[str, Any]]) -> None:
    assert _run(tmp_path, "destroy", changes) == 1


def test_an_ordinary_plan_may_create_and_update(tmp_path: Path) -> None:
    changes = [
        _change("azurerm_x.a", ["create"], ""),
        _change("azurerm_x.b", ["update"], INVENTORY[0]),
        _change("azurerm_x.c", ["no-op"], INVENTORY[1]),
        _change("azurerm_x.d", ["read"], INVENTORY[1]),
    ]
    assert _run(tmp_path, "ordinary", changes) == 0


@pytest.mark.parametrize(
    "actions",
    [["delete"], ["delete", "create"], ["create", "delete"], ["forget"]],
    ids=["delete", "replace", "create before destroy", "forget"],
)
def test_an_ordinary_plan_never_deletes_or_replaces(tmp_path: Path, actions: list[str]) -> None:
    changes = [
        _change("azurerm_x.ok", ["update"], INVENTORY[0]),
        _change("azurerm_x.db", actions, INVENTORY[1]),
    ]
    assert _run(tmp_path, "ordinary", changes) == 1


JOB = f"{RG}/Microsoft.App/jobs/caj-spa-worker"


@pytest.mark.parametrize("actions", [["delete", "create"], ["create", "delete"]])
def test_an_ordinary_plan_may_replace_a_job_to_switch_its_trigger(
    tmp_path: Path, actions: list[str]
) -> None:
    # Activation swaps manual for schedule or queue triggers, which Azure can't change in place.
    changes = [_change('azurerm_container_app_job.this["worker"]', actions, JOB)]
    assert _run(tmp_path, "ordinary", changes) == 0


@pytest.mark.parametrize("actions", [["delete"], ["forget"]])
def test_an_ordinary_plan_still_never_drops_a_job(tmp_path: Path, actions: list[str]) -> None:
    changes = [_change('azurerm_container_app_job.this["worker"]', actions, JOB)]
    assert _run(tmp_path, "ordinary", changes) == 1
