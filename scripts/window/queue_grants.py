"""Pick the worker's old work-queue grants to retire, and check what remains.

Usage:
    python scripts/window/queue_grants.py retire <assignments.json> <worker> <queue ID> <role ID>
    python scripts/window/queue_grants.py verify <assignments.json> <worker> <queue ID> <role ID>

``assignments.json`` is ``az role assignment list --assignee <worker> --all -o json``.

``retire`` prints the ID of each old grant on the work queue (Message Processor and the two
roles granted by hand), one per line, once the queue worker role is granted there. Anything
else that reaches the queue, at any scope, is refused, so nothing is removed around an
unexplained grant.

``verify`` holds only when the queue worker role on the work queue is the worker's sole grant
that reaches it: no fallback masks a missing permission.

Exit 0 when it holds, 1 when it doesn't, 2 on bad arguments.
"""

import json
import sys
from pathlib import Path
from typing import Any

# Built-in role IDs, the same in every tenant.
LEGACY = {
    "8a0f0c08-91a1-4084-bc3d-661d67233fed": "Storage Queue Data Message Processor",
    "19e7f393-937e-4f77-808e-94535e297925": "Storage Queue Data Reader",
    "974c5e8b-45b9-4653-ba55-5f855dd0fb88": "Storage Queue Data Contributor",
}


def _guid(role_definition_id: str) -> str:
    return role_definition_id.rstrip("/").rsplit("/", 1)[-1].lower()


def _reaching(assignments: list[dict[str, Any]], worker: str, queue: str) -> list[dict[str, Any]]:
    """The worker's assignments whose scope is the queue or any scope above it."""
    queue = queue.lower().rstrip("/")
    found = []
    for a in assignments:
        scope = str(a.get("scope", "")).lower().rstrip("/")
        above = queue == scope or queue.startswith(scope + "/")
        if str(a.get("principalId", "")).lower() == worker.lower() and scope and above:
            found.append(a)
    return found


def _is(a: dict[str, Any], role: str, queue: str) -> bool:
    on_queue = str(a.get("scope", "")).lower().rstrip("/") == queue.lower().rstrip("/")
    return on_queue and _guid(str(a.get("roleDefinitionId", ""))) == _guid(role)


def retire(
    assignments: list[dict[str, Any]], worker: str, queue: str, role: str
) -> tuple[list[str], list[str]]:
    """The old grants to remove, or why none may be.

    Args:
        assignments (list[dict[str, Any]]): The worker's role assignments, as ``az`` lists them.
        worker (str): The worker identity's verified object ID.
        queue (str): The work queue's resource ID.
        role (str): The queue worker role's definition ID (or its GUID).

    Returns:
        tuple[list[str], list[str]]: The assignment IDs to remove, and the problems; the IDs
        are empty whenever there is a problem.
    """
    reaching = _reaching(assignments, worker, queue)
    problems = []
    if sum(_is(a, role, queue) for a in reaching) != 1:
        problems.append(
            "the queue worker role isn't granted once on the work queue: nothing removed"
        )
    old = [a for a in reaching if any(_is(a, legacy, queue) for legacy in LEGACY)]
    for a in reaching:
        if not _is(a, role, queue) and a not in old:
            problems.append(
                f"an unexpected grant reaches the work queue: {a.get('id')}: nothing removed"
            )
    return ([] if problems else [str(a["id"]) for a in old]), problems


def verify(assignments: list[dict[str, Any]], worker: str, queue: str, role: str) -> list[str]:
    """Problems unless the queue worker role is the worker's only grant reaching the queue.

    Args:
        assignments (list[dict[str, Any]]): The worker's role assignments, as ``az`` lists them.
        worker (str): The worker identity's verified object ID.
        queue (str): The work queue's resource ID.
        role (str): The queue worker role's definition ID (or its GUID).

    Returns:
        list[str]: One line per problem; empty when it holds.
    """
    reaching = _reaching(assignments, worker, queue)
    if len(reaching) == 1 and _is(reaching[0], role, queue):
        return []
    found = [str(a.get("id")) for a in reaching if not _is(a, role, queue)]
    return [f"the worker's work-queue rights aren't the queue worker role alone: {found or 'none'}"]


def main(argv: list[str] | None = None) -> int:
    """Run the check.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when it holds, 1 when it doesn't, 2 on bad arguments.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 5 or args[0] not in ("retire", "verify"):
        print(__doc__, file=sys.stderr)
        return 2
    command, path, worker, queue, role = args
    assignments = json.loads(Path(path).read_text(encoding="utf-8"))
    if command == "retire":
        ids, problems = retire(assignments, worker, queue, role)
        print("\n".join(ids))
    else:
        problems = verify(assignments, worker, queue, role)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
