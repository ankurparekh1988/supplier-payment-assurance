"""Check what a saved plan deletes before anything applies it.

Usage:
    python scripts/window/plan_guard.py ordinary <plan.json>
    python scripts/window/plan_guard.py destroy <plan.json> <inventory file> --epoch <uuid>

``ordinary``: any plan other than a destroy deletes, replaces or forgets nothing. Data lives
in the database, queues and vault, so a delete outside the proved destroy could lose it. The
one exception is replacing a Container Apps job: it holds no data, its identity is a separate
resource, and switching between manual and scheduled or queue triggers can't happen in place.

``destroy``: the plan only deletes. Its top-level deletions equal the inventory (ARM IDs,
one per line), each tagged with this window's epoch, since names are reused across windows.
Every other deletion is a child of an inventoried resource in the same subscription and
group, or a state-only resource named below. Anything else, the group itself included, is
refused. Exit 0 when the check holds, 1 when it doesn't, 2 on bad arguments.
"""

import argparse
import json
import sys
from pathlib import Path
from typing import Any

# Resources that exist only in Terraform state; deleting them touches nothing in Azure.
STATE_ONLY = frozenset({"random_string"})
# Stateless resources an ordinary plan may replace, never just delete.
REPLACEABLE = frozenset({"azurerm_container_app_job"})
REPLACE = ({"delete", "create"}, 2)
# /subscriptions/<s>/resourceGroups/<g>/providers/<namespace>/<type>/<name>
TOP_LEVEL_SLASHES = 8
IGNORED = (["no-op"], ["read"])


def _changes(plan_path: Path) -> list[dict[str, Any]]:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    return [c for c in plan.get("resource_changes", []) if c["change"]["actions"] not in IGNORED]


def ordinary(plan_path: Path) -> list[str]:
    """Problems with a plan that must delete nothing.

    Args:
        plan_path (Path): ``terraform show -json`` of the saved plan.

    Returns:
        list[str]: One line per deleting change; empty when the plan holds.
    """
    return [
        f"an ordinary plan may not {'/'.join(c['change']['actions'])} {c['address']}"
        for c in _changes(plan_path)
        if {"delete", "forget"} & set(c["change"]["actions"]) and not _replaceable(c)
    ]


def _replaceable(change: dict[str, Any]) -> bool:
    actions = change["change"]["actions"]
    return change.get("type") in REPLACEABLE and (set(actions), len(actions)) == REPLACE


def _group_prefix(inventory: set[str]) -> str | None:
    prefixes = {"/".join(r.split("/")[:5]) + "/providers/" for r in inventory}
    return prefixes.pop() if len(prefixes) == 1 else None


def destroy(plan_path: Path, inventory: set[str], epoch: str) -> list[str]:
    """Problems with a destroy plan against the proved inventory.

    Args:
        plan_path (Path): ``terraform show -json`` of the saved plan.
        inventory (set[str]): The proved top-level resource IDs, lower case.
        epoch (str): The window's epoch.

    Returns:
        list[str]: What is wrong; empty when the plan deletes exactly the inventory.
    """
    if not inventory:
        return ["an empty inventory proves nothing"]
    prefix = _group_prefix(inventory)
    if prefix is None or not all(r.count("/") == TOP_LEVEL_SLASHES for r in inventory):
        return ["the inventory isn't one group's top-level resources"]
    problems, top = [], set()
    for change in _changes(plan_path):
        address, actions = change["address"], change["change"]["actions"]
        before = change["change"].get("before") or {}
        resource_id = str(before.get("id") or "").lower()
        if actions != ["delete"]:
            problems.append(f"the plan does more than delete: {address} {actions}")
        elif change.get("type") in STATE_ONLY:
            continue
        elif not resource_id.startswith(prefix):
            problems.append(f"not a resource of the window's group: {address} {resource_id!r}")
        elif resource_id.count("/") == TOP_LEVEL_SLASHES:
            top.add(resource_id)
            tagged = (before.get("tags") or {}).get("window_epoch")
            if tagged != epoch:
                problems.append(f"{resource_id} belongs to epoch {tagged}, not {epoch}")
        elif not any(resource_id.startswith(f"{parent}/") for parent in inventory):
            problems.append(f"outside every inventoried resource: {resource_id}")
    problems += [f"not in the inventory: {r}" for r in sorted(top - inventory)]
    problems += [f"in the inventory but not deleted: {r}" for r in sorted(inventory - top)]
    return problems


def main(argv: list[str] | None = None) -> int:
    """Run one check.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when it holds, 1 when it doesn't.
    """
    parser = argparse.ArgumentParser(prog="plan_guard")
    modes = parser.add_subparsers(dest="mode", required=True)
    modes.add_parser("ordinary").add_argument("plan", type=Path)
    proved = modes.add_parser("destroy")
    proved.add_argument("plan", type=Path)
    proved.add_argument("inventory", type=Path)
    proved.add_argument("--epoch", required=True)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    if args.mode == "ordinary":
        problems = ordinary(args.plan)
    else:
        lines = args.inventory.read_text(encoding="utf-8").splitlines()
        inventory = {line.strip().lower() for line in lines if line.strip()}
        problems = destroy(args.plan, inventory, args.epoch)
    for problem in problems:
        print(problem, file=sys.stderr)
    if not problems:
        print(f"{args.mode} plan holds")
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
