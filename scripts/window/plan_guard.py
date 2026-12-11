"""Check that a saved plan deletes nothing before anything applies it.

Usage:
    python scripts/window/plan_guard.py <plan.json>

Any plan other than teardown's deletes, replaces or forgets nothing. Data lives in the
database, queues and vault, so a delete could lose it. Exit 0 when the plan holds, 1 when it
doesn't, 2 on bad arguments.
"""

import json
import sys
from pathlib import Path
from typing import Any

IGNORED = (["no-op"], ["read"])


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


def main(argv: list[str] | None = None) -> int:
    """Run the check.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when the plan holds, 1 when it doesn't, 2 on bad arguments.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    found = problems(Path(args[0]))
    for problem in found:
        print(problem, file=sys.stderr)
    if not found:
        print("The plan deletes nothing")
    return 1 if found else 0


if __name__ == "__main__":
    raise SystemExit(main())
