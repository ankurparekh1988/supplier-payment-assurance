"""Check that a saved plan deletes nothing before anything applies it.

Usage:
    python scripts/window/plan_guard.py <plan.json>
    python scripts/window/plan_guard.py <plan.json> --destroy-within <group ID>/

Any plan other than teardown's deletes, replaces or forgets nothing. Data lives in the
database, queues and vault, so a delete could lose it. Teardown's plan only deletes, and only
inside the platform's group (never the group itself), apart from state-only resources;
the group ID is ``/subscriptions/<s>/resourceGroups/<g>``.
Exit 0 when the plan holds, 1 when it doesn't, 2 on bad arguments.
"""

import json
import sys
from pathlib import Path
from typing import Any

IGNORED = (["no-op"], ["read"])
# Resources that exist only in Terraform state; deleting them touches nothing in Azure.
STATE_ONLY = frozenset({"random_string"})


def _changes(plan_path: Path) -> list[dict[str, Any]]:
    plan = json.loads(plan_path.read_text(encoding="utf-8"))
    return [c for c in plan.get("resource_changes", []) if c["change"]["actions"] not in IGNORED]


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
