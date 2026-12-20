"""The worker's queue transition removes exactly the old grants and keeps the scoped role."""

import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from scripts.window import queue_grants

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "window" / "queue_grants.py"
WORKER = "00000000-0000-0000-0000-0000000000e2"
MAINTENANCE = "00000000-0000-0000-0000-0000000000e3"
GROUP = "/subscriptions/s1/resourceGroups/rg-spa-dev-uks"
ACCOUNT = f"{GROUP}/providers/Microsoft.Storage/storageAccounts/stspadev"
WORK = f"{ACCOUNT}/queueServices/default/queues/spa-work"
POISON = f"{ACCOUNT}/queueServices/default/queues/spa-poison"
BUILTIN = "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/"
ROLE = BUILTIN + "6b1f5a52-1c87-5a3f-9b77-1d5a9b4b2f11"
PROCESSOR, READER, CONTRIBUTOR = (
    "8a0f0c08-91a1-4084-bc3d-661d67233fed",
    "19e7f393-937e-4f77-808e-94535e297925",
    "974c5e8b-45b9-4653-ba55-5f855dd0fb88",
)
SENDER = "c6a89b2d-59bc-44d0-9896-0f6e12d7b80a"


def _grant(name: str, role: str, scope: str = WORK, who: str = WORKER) -> dict[str, Any]:
    role_id = role if role.startswith("/") else BUILTIN + role
    return {
        "id": f"{scope}/providers/Microsoft.Authorization/roleAssignments/{name}",
        "principalId": who,
        "roleDefinitionId": role_id,
        "scope": scope,
    }


STAGED = [
    _grant("scoped", ROLE),
    _grant("processor", PROCESSOR),
    _grant("hand-reader", READER),
    _grant("hand-contributor", CONTRIBUTOR),
    _grant("poison-sender", SENDER, POISON),  # stays: the worker sends to poison
    _grant("acr", "7f951dda-4ed3-4680-a7ca-43fe172d538d", f"{GROUP}/providers/x/registries/cr"),
    _grant("other-worker", PROCESSOR, WORK, MAINTENANCE),  # someone else's
]


def test_retire_names_exactly_the_three_old_grants() -> None:
    ids, problems = queue_grants.retire(STAGED, WORKER, WORK, ROLE)
    assert problems == []
    assert sorted(i.rsplit("/", 1)[-1] for i in ids) == [
        "hand-contributor",
        "hand-reader",
        "processor",
    ]


def test_retire_is_idempotent_once_they_are_gone() -> None:
    assert queue_grants.retire(STAGED[:1] + STAGED[4:], WORKER, WORK, ROLE) == ([], [])


def test_nothing_is_retired_before_the_scoped_role() -> None:
    ids, problems = queue_grants.retire(STAGED[1:], WORKER, WORK, ROLE)
    assert ids == []
    assert "isn't granted once on the work queue" in problems[0]


@pytest.mark.parametrize(
    "unexpected",
    [
        _grant("account-contributor", CONTRIBUTOR, ACCOUNT),
        _grant("group-processor", PROCESSOR, GROUP),
        _grant("owner-of-the-queue", "8e3af657-a8ff-443c-a75c-2fe8c4bcb635"),
        _grant("scoped-at-account", ROLE, ACCOUNT),
    ],
    ids=[
        "contributor on the account",
        "processor on the group",
        "another role",
        "role above the queue",
    ],
)
def test_nothing_is_retired_around_an_unexplained_grant(unexpected: dict[str, Any]) -> None:
    ids, problems = queue_grants.retire([*STAGED, unexpected], WORKER, WORK, ROLE)
    assert ids == []
    assert unexpected["id"] in " ".join(problems)


def test_verify_holds_only_for_the_scoped_role_alone() -> None:
    final = [STAGED[0], *STAGED[4:]]
    assert queue_grants.verify(final, WORKER, WORK, ROLE) == []
    assert queue_grants.verify(STAGED, WORKER, WORK, ROLE) != []  # fallbacks still there
    assert queue_grants.verify(STAGED[4:], WORKER, WORK, ROLE) != []  # nothing at all
    broader = [*final, _grant("account-reader", READER, ACCOUNT)]
    assert queue_grants.verify(broader, WORKER, WORK, ROLE) != []  # a fallback from above


def test_the_command_prints_the_ids_and_refuses_with_status_one(tmp_path: Path) -> None:
    listed = tmp_path / "assignments.json"
    listed.write_text(json.dumps(STAGED))
    args = [sys.executable, str(SCRIPT), "retire", str(listed), WORKER, WORK, ROLE]
    done = subprocess.run(args, capture_output=True, text=True, check=False)  # noqa: S603
    assert done.returncode == 0
    assert len(done.stdout.split()) == 3
    args[2] = "verify"
    assert subprocess.run(args, capture_output=True, check=False).returncode == 1  # noqa: S603
