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


def test_a_teardown_of_the_retained_platform_stays_in_its_group(tmp_path: Path) -> None:
    queue = (
        GROUP + "providers/Microsoft.Storage/storageAccounts/stspadev/queueServices/default/queues/"
    )
    assignment = "/providers/Microsoft.Authorization/roleAssignments/"
    populated = [
        _deleting(
            'azurerm_role_assignment.queue["worker-process-work"]', f"{queue}spa-work{assignment}1"
        ),
        _deleting(
            'azurerm_role_assignment.queue["worker-send-poison"]', f"{queue}spa-poison{assignment}2"
        ),
        _deleting("azurerm_role_assignment.worker_queue[0]", f"{queue}spa-work{assignment}3"),
        _deleting(
            'azurerm_user_assigned_identity.runtime["worker"]', GROUP + "providers/x/id-spa-worker"
        ),
        _deleting("azurerm_storage_queue.this", f"{queue}spa-work"),
    ]
    assert _destroy(tmp_path, populated) == 0
    # The ledger's grants live in the bootstrap's locked account; the platform never holds them.
    ledger = (
        "/subscriptions/s1/resourceGroups/rg-spa-bootstrap-uks/providers/Microsoft.Storage/"
        f"storageAccounts/stspaldgabc123/tableServices/default/tables/spendledger{assignment}4"
    )
    assert (
        _destroy(tmp_path, [*populated, _deleting("azurerm_role_assignment.ledger", ledger)]) == 1
    )


def test_a_deploy_after_the_owner_removed_message_processor_holds(tmp_path: Path) -> None:
    # The transition removed the assignment outside Terraform and the setting dropped it from
    # the configuration: the refresh forgets it, and no change remains.
    plan = tmp_path / "plan.json"
    drift = {
        "address": 'azurerm_role_assignment.queue["worker-process-work"]',
        "change": {"actions": ["delete"]},
    }
    plan.write_text(json.dumps({"resource_drift": [drift], "resource_changes": []}))
    args = [sys.executable, str(SCRIPT), str(plan)]
    assert subprocess.run(args, capture_output=True, check=False).returncode == 0  # noqa: S603
    # Retired in the setting while the assignment still exists: the deploy would delete it.
    deleting = _change('azurerm_role_assignment.queue["worker-process-work"]', ["delete"])
    assert _run(tmp_path, [deleting]) == 1


WINDOW_ID = "/subscriptions/s1/resourceGroups/rg-spa-dev-uks"
CONDITION = 'module.bootstrap.azurerm_role_assignment.window_constrained_rbac_admin["deploy"]'


def _bootstrap_plan(changes: list[dict[str, Any]], window_id: str = WINDOW_ID) -> dict[str, Any]:
    window = {
        "address": "module.bootstrap.azurerm_resource_group.window",
        "values": {"id": window_id},
    }
    bootstrap = {"address": "module.bootstrap", "resources": [window]}
    return {
        "prior_state": {"values": {"root_module": {"child_modules": [bootstrap]}}},
        "resource_changes": changes,
    }


WORKER = "00000000-0000-0000-0000-0000000000e2"
MAINTENANCE = "00000000-0000-0000-0000-0000000000e3"


def _retained(
    tmp_path: Path, plan: dict[str, Any], group: str = WINDOW_ID, worker: str = WORKER
) -> tuple[int, str]:
    path = tmp_path / "plan.json"
    path.write_text(json.dumps(plan))
    args = [sys.executable, str(SCRIPT), str(path), "--retained-bootstrap", group, worker]
    done = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603
    return done.returncode, done.stderr


def _condition_update(address: str = CONDITION, **extra: str) -> dict[str, Any]:
    before = {"id": "a1", "condition": "old", "principal_id": "p1", **extra}
    after = {"id": "a1", "condition": "new", "principal_id": "p1"}
    return {"address": address, "change": {"actions": ["update"], "before": before, "after": after}}


def _worker_grant(scope: str, actions: list[str], principal: str = WORKER) -> dict[str, Any]:
    values = {"principal_id": principal, "role_definition_name": "x"}
    before = values if actions == ["no-op"] else None
    return {
        "address": f'module.bootstrap.azurerm_role_assignment.worker_ledger["{scope}"]',
        "change": {"actions": actions, "before": before, "after": values},
    }


LEDGER_CHANGE = [
    _change("module.bootstrap.azurerm_role_definition.queue_worker", ["create"]),
    _change("module.bootstrap.module.ledger.azurerm_storage_account.this", ["create"]),
    _change("module.bootstrap.module.ledger.azurerm_management_lock.this", ["create"]),
    _change('module.bootstrap.module.ledger.azurerm_storage_table.this["spendledger"]', ["create"]),
    _change('module.bootstrap.azurerm_role_assignment.owner_ledger["table"]', ["create"]),
    _change('module.bootstrap.azurerm_role_assignment.cost_ledger["snapshots"]', ["create"]),
    _worker_grant("table", ["create"]),
    _worker_grant("snapshots", ["create"]),
    _change("module.bootstrap.azurerm_resource_group.window", ["no-op"]),
    _condition_update(),
    _condition_update(CONDITION.replace("deploy", "reaper")),
]


def test_the_ledger_change_applies_to_the_retained_platform(tmp_path: Path) -> None:
    assert _retained(tmp_path, _bootstrap_plan(LEDGER_CHANGE)) == (0, "")


def test_the_ledger_change_refuses_another_target(tmp_path: Path) -> None:
    other = "/subscriptions/s2/resourceGroups/rg-spa-dev-uks"
    code, err = _retained(tmp_path, _bootstrap_plan(LEDGER_CHANGE, other))
    assert code == 1
    assert "isn't the bootstrap of" in err
    # No prior state at all: a first run, never the retained path.
    assert _retained(tmp_path, {"resource_changes": LEDGER_CHANGE})[0] == 1


@pytest.mark.parametrize(
    "unexpected",
    [
        _change("module.bootstrap.azurerm_role_assignment.cost_ledger_extra", ["create"]),
        _change("module.bootstrap.module.data.azurerm_storage_container.this", ["create"]),
        _change("module.bootstrap.module.state.azurerm_storage_account.this", ["update"]),
        _change(
            "module.bootstrap.module.ledger.azurerm_storage_account.this", ["delete", "create"]
        ),
        _change('module.bootstrap.azurerm_role_assignment.worker_ledger["table"]', ["delete"]),
        _change("module.bootstrap.azurerm_role_assignment.deploy_window", ["forget"]),
        _change(
            'module.bootstrap.azurerm_role_assignment.window_constrained_rbac_admin["deploy"]',
            ["delete", "create"],
        ),
        _condition_update(principal_id="p0"),
        _condition_update(
            'module.bootstrap.azurerm_role_assignment.window_constrained_rbac_admin["cost"]'
        ),
    ],
    ids=[
        "unrelated grant",
        "unrelated create",
        "unrelated update",
        "replacement",
        "delete",
        "forget",
        "condition replaced",
        "more than the condition",
        "another identity's condition",
    ],
)
def test_the_ledger_change_refuses_anything_else(
    tmp_path: Path, unexpected: dict[str, Any]
) -> None:
    code, err = _retained(tmp_path, _bootstrap_plan([*LEDGER_CHANGE, unexpected]))
    assert code == 1
    assert unexpected["address"] in err


def test_the_worker_grants_must_name_the_verified_worker(tmp_path: Path) -> None:
    # A stale exported ID planned the grants to another identity: refused before any apply.
    stale = [c for c in LEDGER_CHANGE if "worker_ledger" not in c["address"]]
    stale += [
        _worker_grant("table", ["create"], MAINTENANCE),
        _worker_grant("snapshots", ["create"], MAINTENANCE),
    ]
    code, err = _retained(tmp_path, _bootstrap_plan(stale))
    assert code == 1
    assert "isn't granted to the verified worker" in err
    # The plan names the right worker, but the verified one is someone else.
    assert _retained(tmp_path, _bootstrap_plan(LEDGER_CHANGE), worker=MAINTENANCE)[0] == 1


def test_both_worker_grants_are_required(tmp_path: Path) -> None:
    one = [c for c in LEDGER_CHANGE if not c["address"].endswith('["snapshots"]')]
    code, err = _retained(tmp_path, _bootstrap_plan(one))
    assert code == 1
    assert "aren't both planned" in err


def test_a_repeat_checks_the_unchanged_worker_grants(tmp_path: Path) -> None:
    repeat = [_worker_grant("table", ["no-op"]), _worker_grant("snapshots", ["no-op"])]
    assert _retained(tmp_path, _bootstrap_plan(repeat)) == (0, "")
    wrong = [_worker_grant("table", ["no-op"], MAINTENANCE), _worker_grant("snapshots", ["no-op"])]
    assert _retained(tmp_path, _bootstrap_plan(wrong))[0] == 1
