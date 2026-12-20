"""Pick the worker's old work-queue grants to retire, and check its effective queue access.

Usage:
    python scripts/window/queue_grants.py retire <evidence dir> <worker> <queue ID> <prefix>
    python scripts/window/queue_grants.py verify <evidence dir> <worker> <queue ID> <prefix>

The evidence directory holds what ``scripts/retire-queue-grants.sh`` reads from Azure:

- ``role.json``: the queue worker role's definition (``az role definition list``);
- ``direct.json``: the worker's own assignments (``az role assignment list --assignee --all``);
- ``effective.json``: every assignment Azure says reaches the work queue, for any principal,
  inherited ones included (``az role assignment list --scope <queue> --include-inherited``);
- ``groups.json``: the worker's transitive group memberships (Microsoft Graph
  ``transitiveMemberOf``).

A missing or incomplete file leaves the access unverified, which is a problem.

``retire`` prints the ID of each old grant to remove, one per line. These are only Message
Processor and the two roles granted by hand, assigned directly to the worker on the work queue.
It prints them only when the replacement is in place: the expected role, with exactly its
permissions, granted directly to the worker on that queue, with no condition, and old enough
to have taken effect. Nothing else may reach the queue for the worker or any of its groups.

``verify`` holds when the replacement is the worker's only access to the queue.

Exit 0 when it holds, 1 when it doesn't, 2 on bad arguments.
"""

import json
import sys
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

# Built-in role IDs, the same in every tenant.
LEGACY = {
    "8a0f0c08-91a1-4084-bc3d-661d67233fed": "Storage Queue Data Message Processor",
    "19e7f393-937e-4f77-808e-94535e297925": "Storage Queue Data Reader",
    "974c5e8b-45b9-4653-ba55-5f855dd0fb88": "Storage Queue Data Contributor",
}
QUEUES = "Microsoft.Storage/storageAccounts/queueServices/queues"
ROLE_ACTIONS = frozenset({f"{QUEUES}/read"})
ROLE_DATA_ACTIONS = frozenset(
    {f"{QUEUES}/messages/read", f"{QUEUES}/messages/write", f"{QUEUES}/messages/process/action"}
)
# Azure applies a new role assignment within minutes; the retirement waits well past that.
READY_AFTER = timedelta(minutes=30)
MANAGEMENT_GROUPS = "/providers/microsoft.management/managementgroups/"


class UnverifiedError(Exception):
    """Evidence is missing or incomplete, so the access can't be established."""


@dataclass(frozen=True)
class Evidence:
    """What Azure reports about the worker's access to the work queue.

    Attributes:
        role (list[dict[str, Any]]): Definitions named as the queue worker role.
        direct (list[dict[str, Any]]): The worker's own assignments, at every scope.
        effective (list[dict[str, Any]]): Every assignment reaching the queue, any principal.
        groups (frozenset[str]): The worker's transitive group object IDs, lowercase.
    """

    role: list[dict[str, Any]]
    direct: list[dict[str, Any]]
    effective: list[dict[str, Any]]
    groups: frozenset[str]


def _list(path: Path) -> list[dict[str, Any]]:
    try:
        value = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise UnverifiedError(f"{path.name} couldn't be read") from error
    if not isinstance(value, list):
        raise UnverifiedError(f"{path.name} isn't a list")
    return value


def load(directory: Path) -> Evidence:
    """Read the evidence directory.

    Args:
        directory (Path): Holds ``role.json``, ``direct.json``, ``effective.json`` and
            ``groups.json``.

    Returns:
        Evidence: The parsed evidence.

    Raises:
        UnverifiedError: A file is missing or unreadable, or the group listing is paged.
    """
    try:
        groups = json.loads((directory / "groups.json").read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise UnverifiedError("the worker's group memberships couldn't be read") from error
    if not isinstance(groups, dict) or not isinstance(groups.get("value"), list):
        raise UnverifiedError("the worker's group memberships couldn't be read")
    if groups.get("@odata.nextLink"):
        raise UnverifiedError("the worker's group memberships are only partly listed")
    return Evidence(
        role=_list(directory / "role.json"),
        direct=_list(directory / "direct.json"),
        effective=_list(directory / "effective.json"),
        groups=frozenset(str(g.get("id", "")).lower() for g in groups["value"]),
    )


def queue_worker_guid(prefix: str) -> str:
    """The queue worker role's ID, derived as the bootstrap derives it (``uuidv5("url", ...)``)."""
    return str(uuid.uuid5(uuid.NAMESPACE_URL, f"https://{prefix}/roles/queue-worker"))


def _guid(role_definition_id: str) -> str:
    return role_definition_id.rstrip("/").rsplit("/", 1)[-1].lower()


def _scope(a: dict[str, Any]) -> str:
    return str(a.get("scope", "")).lower().rstrip("/")


def _principal(a: dict[str, Any]) -> str:
    return str(a.get("principalId", "")).lower()


def _role_problems(ev: Evidence, guid: str) -> list[str]:
    if len(ev.role) != 1 or str(ev.role[0].get("name", "")).lower() != guid:
        return [f"the queue worker role isn't the expected definition {guid}"]
    permissions = ev.role[0].get("permissions") or []
    if len(permissions) != 1:
        return ["the queue worker role's permissions aren't the reviewed ones"]
    p = permissions[0]
    exact = (
        frozenset(p.get("actions") or []) == ROLE_ACTIONS
        and frozenset(p.get("dataActions") or []) == ROLE_DATA_ACTIONS
        and not p.get("notActions")
        and not p.get("notDataActions")
    )
    return [] if exact else ["the queue worker role's permissions aren't the reviewed ones"]


def _ready(a: dict[str, Any], now: datetime) -> bool:
    try:
        created = datetime.fromisoformat(str(a.get("createdOn")))
    except ValueError:
        return False
    return created.tzinfo is not None and now - created >= READY_AFTER


def _replacement(
    ev: Evidence, worker: str, queue: str, guid: str, now: datetime
) -> tuple[dict[str, Any] | None, list[str]]:
    matches = [a for a in ev.effective if _guid(str(a.get("roleDefinitionId", ""))) == guid]
    if len(matches) != 1:
        return None, [
            f"the queue worker role isn't assigned exactly once on the queue: {len(matches)}"
        ]
    a = matches[0]
    problems = []
    if _principal(a) != worker or _scope(a) != queue:
        problems.append(
            f"the queue worker role isn't the worker's, on the work queue: {a.get('id')}"
        )
    if a.get("condition"):
        problems.append(f"the queue worker role is limited by a condition: {a.get('id')}")
    if not _ready(a, now):
        problems.append(f"the queue worker role isn't {READY_AFTER} old yet: {a.get('id')}")
    return a, problems


def _direct_reach(a: dict[str, Any], worker: str, queue: str) -> bool:
    scope = _scope(a)
    above = bool(scope) and (queue == scope or queue.startswith(scope + "/"))
    return _principal(a) == worker and (above or scope.startswith(MANAGEMENT_GROUPS))


def _assess(
    ev: Evidence, worker: str, queue: str, prefix: str, now: datetime
) -> tuple[list[str], list[str]]:
    worker, queue, guid = worker.lower(), queue.lower().rstrip("/"), queue_worker_guid(prefix)
    replacement, problems = _replacement(ev, worker, queue, guid, now)
    problems = _role_problems(ev, guid) + problems
    old = sorted(
        str(a["id"])
        for a in ev.direct
        if _principal(a) == worker
        and _scope(a) == queue
        and _guid(str(a.get("roleDefinitionId", ""))) in LEGACY
    )
    principals = {worker} | ev.groups
    reaching = [a for a in ev.effective if _principal(a) in principals]
    reaching += [a for a in ev.direct if _direct_reach(a, worker, queue)]
    allowed = set(old) | {str((replacement or {}).get("id"))}
    for a in reaching:
        if str(a.get("id")) not in allowed:
            problems.append(f"an unexpected grant reaches the work queue: {a.get('id')}")
    return old, list(dict.fromkeys(problems))


def retire(
    ev: Evidence, worker: str, queue: str, prefix: str, now: datetime
) -> tuple[list[str], list[str]]:
    """The old grants to remove, or why none may be.

    Args:
        ev (Evidence): What Azure reports about the worker's access.
        worker (str): The worker identity's verified object ID.
        queue (str): The work queue's resource ID.
        prefix (str): The name prefix the bootstrap derived the role's ID from.
        now (datetime): The current time, timezone-aware.

    Returns:
        tuple[list[str], list[str]]: The assignment IDs to remove, sorted, and the problems;
        the IDs are empty whenever there is a problem.
    """
    old, problems = _assess(ev, worker, queue, prefix, now)
    return ([] if problems else old), problems


def verify(ev: Evidence, worker: str, queue: str, prefix: str, now: datetime) -> list[str]:
    """Problems unless the replacement is the worker's only access to the queue.

    Args:
        ev (Evidence): What Azure reports about the worker's access.
        worker (str): The worker identity's verified object ID.
        queue (str): The work queue's resource ID.
        prefix (str): The name prefix the bootstrap derived the role's ID from.
        now (datetime): The current time, timezone-aware.

    Returns:
        list[str]: One line per problem; empty when it holds.
    """
    old, problems = _assess(ev, worker, queue, prefix, now)
    return problems + [f"an old grant still reaches the work queue: {i}" for i in old]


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
    command, directory, worker, queue, prefix = args
    now = datetime.now(UTC)
    try:
        ev = load(Path(directory))
    except UnverifiedError as error:
        print(f"{error}: access unverified", file=sys.stderr)
        return 1
    if command == "retire":
        ids, problems = retire(ev, worker, queue, prefix, now)
        print("\n".join(ids))
    else:
        problems = verify(ev, worker, queue, prefix, now)
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
