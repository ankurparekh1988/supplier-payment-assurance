"""Check a destroy plan deletes exactly the proved inventory, and nothing outside it.

Usage: python scripts/window/destroy_scope.py <plan.json> <inventory file>

The inventory lists the window's top-level resources (ARM IDs, one per line). The plan's
top-level deletions must equal it; every other deletion (queues, databases, firewall rules,
role assignments) must sit under one of those resources. Exit 0 when it holds, 1 otherwise.
"""

import json
import sys


def _top_level(resource_id: str) -> bool:
    # /subscriptions/<s>/resourceGroups/<g>/providers/<namespace>/<type>/<name>
    return resource_id.count("/") == 8


def main(plan_path: str, inventory_path: str) -> int:
    with open(plan_path, encoding="utf-8") as handle:
        plan = json.load(handle)
    with open(inventory_path, encoding="utf-8") as handle:
        inventory = {line.strip().lower() for line in handle if line.strip()}
    if not inventory:
        print("an empty inventory proves nothing", file=sys.stderr)
        return 1
    deleted: set[str] = set()
    for change in plan.get("resource_changes", []):
        actions = change["change"]["actions"]
        if actions == ["no-op"] or actions == ["read"]:
            continue
        if actions != ["delete"]:
            print(f"the plan does more than delete: {change['address']} {actions}", file=sys.stderr)
            return 1
        resource_id = str((change["change"].get("before") or {}).get("id") or "").lower()
        if resource_id.startswith("/subscriptions/"):
            deleted.add(resource_id)
    top = {r for r in deleted if _top_level(r)}
    outside = sorted(
        r for r in deleted - top if not any(r.startswith(f"{parent}/") for parent in inventory)
    )
    if top != inventory or outside:
        for r in sorted(top - inventory):
            print(f"not in the inventory: {r}", file=sys.stderr)
        for r in sorted(inventory - top):
            print(f"in the inventory but not deleted: {r}", file=sys.stderr)
        for r in outside:
            print(f"outside every inventoried resource: {r}", file=sys.stderr)
        return 1
    print(f"the destroy deletes exactly the {len(top)} inventoried resources")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1], sys.argv[2]))
