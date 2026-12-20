"""Check that a saved plan deletes nothing before anything applies it.

Usage:
    python scripts/window/plan_guard.py <plan.json>
    python scripts/window/plan_guard.py <plan.json> --destroy-within <group ID>/
    python scripts/window/plan_guard.py <plan.json> --retained-bootstrap <group ID> <worker>

Any plan other than teardown's deletes, replaces or forgets nothing. Data lives in the
database, queues and vault, so a delete could lose it. Teardown's plan only deletes, and only
inside the platform's group (never the group itself), apart from state-only resources;
the group ID is ``/subscriptions/<s>/resourceGroups/<g>``. The ledger's bootstrap change on
the retained platform may only add the ledger and the queue role and update two conditions in
place, against the bootstrap state of that window group, and both worker ledger grants must
name the worker the owner verified.
Exit 0 when the plan holds, 1 when it doesn't, 2 on bad arguments.
"""

import json
import sys
from pathlib import Path
from typing import Any

IGNORED = (["no-op"], ["read"])
# Resources that exist only in Terraform state; deleting them touches nothing in Azure.
STATE_ONLY = frozenset({"random_string"})

# The ledger's bootstrap change on the retained platform: what it may add, and the two
# role-assignment rights whose conditions (the allow-listed roles) it may update in place.
RETAINED_CREATES = (
    "module.bootstrap.azurerm_role_definition.queue_worker",
    "module.bootstrap.module.ledger.",
    "module.bootstrap.azurerm_role_assignment.owner_ledger[",
    "module.bootstrap.azurerm_role_assignment.cost_ledger[",
    "module.bootstrap.azurerm_role_assignment.worker_ledger[",
)
RETAINED_CONDITIONS = frozenset(
    f'module.bootstrap.azurerm_role_assignment.window_constrained_rbac_admin["{who}"]'
    for who in ("deploy", "reaper")
)
WINDOW_GROUP = "module.bootstrap.azurerm_resource_group.window"
WORKER_LEDGER = "module.bootstrap.azurerm_role_assignment.worker_ledger["
WORKER_GRANTS = frozenset(f'{WORKER_LEDGER}"{scope}"]' for scope in ("table", "snapshots"))


def _read(plan_path: Path) -> dict[str, Any]:
    plan: dict[str, Any] = json.loads(plan_path.read_text(encoding="utf-8"))
    return plan


def _changes(plan_path: Path) -> list[dict[str, Any]]:
    plan = _read(plan_path)
    return [c for c in plan.get("resource_changes", []) if c["change"]["actions"] not in IGNORED]


def _state_resources(module: dict[str, Any]) -> list[dict[str, Any]]:
    found = list(module.get("resources", []))
    for child in module.get("child_modules", []):
        found += _state_resources(child)
    return found


def problems(plan_path: Path) -> list[str]:
    """Problems with a plan that must delete nothing.

    Args:
        plan_path (Path): ``terraform show -json`` of the saved plan.

    Returns:
        list[str]: One line per deleting change; empty when the plan holds.
    """
    return [
        f"the plan may not {'/'.join(c['change']['actions'])} {c['address']}"
        for c in _changes(plan_path)
        if {"delete", "forget"} & set(c["change"]["actions"])
    ]


def outside(plan_path: Path, group: str) -> list[str]:
    """Problems with a teardown plan: anything but deleting inside the group.

    Args:
        plan_path (Path): ``terraform show -json`` of the saved plan.
        group (str): ``/subscriptions/<s>/resourceGroups/<g>/``, any case.

    Returns:
        list[str]: One line per change outside that; empty when the plan holds.
    """
    prefix = group.lower().rstrip("/") + "/"
    found = []
    for c in _changes(plan_path):
        actions, kind = c["change"]["actions"], c.get("type")
        resource_id = str((c["change"].get("before") or {}).get("id") or "").lower()
        if actions != ["delete"]:
            found.append(f"teardown may only delete: {'/'.join(actions)} {c['address']}")
        elif kind not in STATE_ONLY and not resource_id.startswith(prefix):
            found.append(f"teardown may not delete outside the group: {c['address']}")
    return found


def _allowed_create(address: str) -> bool:
    return any(
        address.startswith(p) if p.endswith((".", "[")) else address == p for p in RETAINED_CREATES
    )


def _worker_grants(plan: dict[str, Any], worker: str) -> list[str]:
    """Problems unless both worker ledger grants, new or unchanged, name ``worker``."""
    found, seen = [], set()
    for c in plan.get("resource_changes", []):
        if not c["address"].startswith(WORKER_LEDGER):
            continue
        seen.add(c["address"])
        values = c["change"].get("after") or c["change"].get("before") or {}
        if str(values.get("principal_id", "")).lower() != worker.lower():
            found.append(f"{c['address']} isn't granted to the verified worker {worker}")
    if seen != WORKER_GRANTS:
        found.append(f"the worker's two ledger grants aren't both planned: {sorted(seen)}")
    return found


def retained_bootstrap(plan_path: Path, group: str, worker: str) -> list[str]:
    """Problems with the ledger's bootstrap change on the retained platform.

    The plan must start from the bootstrap state whose window group is ``group``. It may only
    create the ledger, its grants and the queue role, and update the deployer's and reaper's
    role-assignment conditions in place; anything else, and any delete, replacement or forget,
    is a problem. Both worker ledger grants, whether created now or already there, must name
    ``worker``.

    Args:
        plan_path (Path): ``terraform show -json`` of the saved bootstrap plan.
        group (str): The window group's ID, ``/subscriptions/<s>/resourceGroups/<g>``, any case.
        worker (str): The retained worker's object ID, as verified in Azure.

    Returns:
        list[str]: One line per problem; empty when the plan holds.
    """
    plan = _read(plan_path)
    state = (plan.get("prior_state") or {}).get("values", {}).get("root_module", {})
    windows = [
        str(r.get("values", {}).get("id", ""))
        for r in _state_resources(state)
        if r.get("address") == WINDOW_GROUP
    ]
    found = []
    if [w.lower() for w in windows] != [group.lower().rstrip("/")]:
        found.append(f"the state isn't the bootstrap of {group.rstrip('/')}: nothing applied")
    for c in _changes(plan_path):
        actions, address = c["change"]["actions"], c["address"]
        if actions == ["create"] and _allowed_create(address):
            continue
        if actions == ["update"] and address in RETAINED_CONDITIONS:
            before, after = c["change"].get("before") or {}, c["change"].get("after") or {}
            changed = {k for k in before.keys() | after.keys() if before.get(k) != after.get(k)}
            if changed <= {"condition"}:
                continue
            found.append(
                f"the change may only update the condition of {address}: {sorted(changed)}"
            )
            continue
        found.append(f"the change may not {'/'.join(actions)} {address}")
    return found + _worker_grants(plan, worker)


def main(argv: list[str] | None = None) -> int:
    """Run the check.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when the plan holds, 1 when it doesn't, 2 on bad arguments.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 3 and args[1] == "--destroy-within" and "/resourceGroups/" in args[2]:
        found = outside(Path(args[0]), args[2])
    elif len(args) == 4 and args[1] == "--retained-bootstrap" and "/resourceGroups/" in args[2]:
        found = retained_bootstrap(Path(args[0]), args[2], args[3])
    elif len(args) == 1:
        found = problems(Path(args[0]))
    else:
        print(__doc__, file=sys.stderr)
        return 2
    for problem in found:
        print(problem, file=sys.stderr)
    if not found:
        print("The plan holds")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
