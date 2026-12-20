"""The queue transition removes exactly the old direct grants, and only on verified access."""

import json
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from scripts.window import queue_grants
from scripts.window.queue_grants import Evidence

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "window" / "queue_grants.py"
NOW = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
WORKER = "00000000-0000-0000-0000-0000000000e2"
MAINTENANCE = "00000000-0000-0000-0000-0000000000e3"
GROUP_ID = "00000000-0000-0000-0000-0000000000f9"
GROUP = "/subscriptions/s1/resourceGroups/rg-spa-dev-uks"
ACCOUNT = f"{GROUP}/providers/Microsoft.Storage/storageAccounts/stspadev"
WORK = f"{ACCOUNT}/queueServices/default/queues/spa-work"
POISON = f"{ACCOUNT}/queueServices/default/queues/spa-poison"
DEFINITIONS = "/subscriptions/s1/providers/Microsoft.Authorization/roleDefinitions/"
ROLE_GUID = (
    "fe6abb15-63df-5d37-9d98-dfdba6100c23"  # uuidv5("url", "https://spa/roles/queue-worker")
)
PROCESSOR, READER, CONTRIBUTOR = (
    "8a0f0c08-91a1-4084-bc3d-661d67233fed",
    "19e7f393-937e-4f77-808e-94535e297925",
    "974c5e8b-45b9-4653-ba55-5f855dd0fb88",
)
SENDER = "c6a89b2d-59bc-44d0-9896-0f6e12d7b80a"
OLD = datetime(2026, 1, 1, tzinfo=UTC)  # long past, for the command run on the real clock too
Q = "Microsoft.Storage/storageAccounts/queueServices/queues"


def _grant(
    name: str, role: str, scope: str = WORK, who: str = WORKER, created: datetime = OLD
) -> dict[str, Any]:
    return {
        "id": f"{scope}/providers/Microsoft.Authorization/roleAssignments/{name}",
        "principalId": who,
        "roleDefinitionId": DEFINITIONS + role,
        "scope": scope,
        "condition": None,
        "createdOn": created.isoformat(),
    }


def _role(**change: Any) -> dict[str, Any]:
    permissions = {
        "actions": [f"{Q}/read"],
        "dataActions": [
            f"{Q}/messages/read",
            f"{Q}/messages/write",
            f"{Q}/messages/process/action",
        ],
        "notActions": [],
        "notDataActions": [],
    }
    return {"name": ROLE_GUID, "permissions": [permissions | change]}


SCOPED = _grant("scoped", ROLE_GUID)
LEGACY = [
    _grant("processor", PROCESSOR),
    _grant("hand-reader", READER),
    _grant("hand-contributor", CONTRIBUTOR),
]
ELSEWHERE = [
    _grant("poison-sender", SENDER, POISON),  # stays: the worker sends to poison
    _grant("acr", "7f951dda-4ed3-4680-a7ca-43fe172d538d", f"{GROUP}/providers/x/registries/cr"),
]
OTHERS_ON_QUEUE = [_grant("maintenance-sender", SENDER, WORK, MAINTENANCE)]


def _evidence(
    direct: list[dict[str, Any]] | None = None,
    effective: list[dict[str, Any]] | None = None,
    groups: frozenset[str] = frozenset(),
    role: list[dict[str, Any]] | None = None,
) -> Evidence:
    direct = [SCOPED, *LEGACY, *ELSEWHERE] if direct is None else direct
    on_queue = [a for a in direct if a["scope"] == WORK]
    effective = [*on_queue, *OTHERS_ON_QUEUE] if effective is None else effective
    return Evidence([_role()] if role is None else role, direct, effective, groups)


def _retire(ev: Evidence) -> tuple[list[str], list[str]]:
    return queue_grants.retire(ev, WORKER, WORK, "spa", NOW)


def test_retire_names_exactly_the_three_old_direct_grants() -> None:
    ids, problems = _retire(_evidence())
    assert problems == []
    assert [i.rsplit("/", 1)[-1] for i in ids] == ["hand-contributor", "hand-reader", "processor"]


def test_a_repeat_or_partial_retirement_removes_only_what_is_left() -> None:
    assert _retire(_evidence([SCOPED, *ELSEWHERE])) == ([], [])
    ids, problems = _retire(_evidence([SCOPED, LEGACY[0], *ELSEWHERE]))
    assert (problems, [i.rsplit("/", 1)[-1] for i in ids]) == ([], ["processor"])


@pytest.mark.parametrize(
    ("ev", "why"),
    [
        (_evidence([*LEGACY, *ELSEWHERE]), "assigned exactly once"),
        (_evidence(role=[]), "expected definition"),
        (
            _evidence(role=[_role() | {"name": "6b1f5a52-1c87-5a3f-9b77-1d5a9b4b2f11"}]),
            "expected definition",
        ),
        (_evidence(role=[_role(dataActions=[f"{Q}/messages/read"])]), "permissions"),
        (_evidence(role=[_role(notDataActions=[f"{Q}/messages/write"])]), "permissions"),
        (
            _evidence([SCOPED | {"condition": "@Resource[x] StringEquals 'y'"}, *LEGACY]),
            "condition",
        ),
        (
            _evidence([_grant("scoped", ROLE_GUID, created=NOW - timedelta(minutes=5)), *LEGACY]),
            "old yet",
        ),
        (_evidence([SCOPED | {"createdOn": None}, *LEGACY]), "old yet"),
        (
            _evidence(
                [_grant("scoped", ROLE_GUID, ACCOUNT), *LEGACY],
                [_grant("scoped", ROLE_GUID, ACCOUNT), *LEGACY],
            ),
            "on the work queue",
        ),
        (_evidence([_grant("scoped", ROLE_GUID, WORK, MAINTENANCE), *LEGACY]), "worker's"),
    ],
    ids=[
        "no replacement",
        "role missing",
        "another role ID",
        "fewer permissions",
        "a not-action",
        "conditional replacement",
        "too recent",
        "no creation time",
        "replacement above the queue",
        "replacement for another identity",
    ],
)
def test_nothing_is_retired_without_a_valid_ready_replacement(ev: Evidence, why: str) -> None:
    ids, problems = _retire(ev)
    assert ids == []
    assert why in " ".join(problems)


GROUP_CONTRIBUTOR = _grant("group-contributor", CONTRIBUTOR, WORK, GROUP_ID)
MANAGEMENT = "/providers/Microsoft.Management/managementGroups/root"


@pytest.mark.parametrize(
    "ev",
    [
        # A group the worker belongs to holds Contributor on the queue.
        _evidence(effective=[SCOPED, *LEGACY, GROUP_CONTRIBUTOR], groups=frozenset({GROUP_ID})),
        # Inherited from the resource group, reported by Azure's inherited listing.
        _evidence(effective=[SCOPED, *LEGACY, _grant("rg-contributor", CONTRIBUTOR, GROUP)]),
        # Directly at a management group, above the subscription.
        _evidence([SCOPED, *LEGACY, _grant("mg-contributor", CONTRIBUTOR, MANAGEMENT)]),
        # Directly on the account, even if the inherited listing missed it.
        _evidence([SCOPED, *LEGACY, _grant("account-reader", READER, ACCOUNT)]),
    ],
    ids=["group contributor", "inherited contributor", "management group", "account, direct only"],
)
def test_nothing_is_retired_around_indirect_access(ev: Evidence) -> None:
    ids, problems = _retire(ev)
    assert ids == []
    assert "unexpected grant" in " ".join(problems)


def test_a_group_grant_counts_only_for_the_workers_groups() -> None:
    ev = _evidence(effective=[SCOPED, *LEGACY, GROUP_CONTRIBUTOR], groups=frozenset())
    assert _retire(ev)[1] == []


def test_verify_holds_only_for_the_replacement_alone() -> None:
    final = _evidence([SCOPED, *ELSEWHERE])
    assert queue_grants.verify(final, WORKER, WORK, "spa", NOW) == []
    staged = queue_grants.verify(_evidence(), WORKER, WORK, "spa", NOW)
    assert any("old grant still reaches" in p for p in staged)
    group = _evidence([SCOPED, *ELSEWHERE], [SCOPED, GROUP_CONTRIBUTOR], frozenset({GROUP_ID}))
    assert queue_grants.verify(group, WORKER, WORK, "spa", NOW) != []


def _write(directory: Path, ev: Evidence, groups: Any = None) -> None:
    directory.mkdir(exist_ok=True)
    (directory / "role.json").write_text(json.dumps(ev.role))
    (directory / "direct.json").write_text(json.dumps(ev.direct))
    (directory / "effective.json").write_text(json.dumps(ev.effective))
    listing = {"value": [{"id": g} for g in ev.groups]} if groups is None else groups
    (directory / "groups.json").write_text(json.dumps(listing))


def _run(*args: str) -> subprocess.CompletedProcess[str]:
    command = [sys.executable, str(SCRIPT), *args]
    return subprocess.run(command, capture_output=True, text=True, check=False)  # noqa: S603


def test_the_command_prints_the_ids_and_refuses_with_status_one(tmp_path: Path) -> None:
    _write(tmp_path / "ev", _evidence())
    done = _run("retire", str(tmp_path / "ev"), WORKER, WORK, "spa")
    assert (done.returncode, len(done.stdout.split())) == (0, 3)
    assert _run("verify", str(tmp_path / "ev"), WORKER, WORK, "spa").returncode == 1


@pytest.mark.parametrize(
    "groups",
    [
        {"error": "Authorization_RequestDenied"},
        {"value": [], "@odata.nextLink": "https://next"},
        "missing",
    ],
    ids=["unreadable", "paged", "missing"],
)
def test_unavailable_group_evidence_blocks_retirement(tmp_path: Path, groups: Any) -> None:
    _write(tmp_path / "ev", _evidence(), groups)
    if groups == "missing":
        (tmp_path / "ev" / "groups.json").unlink()
    done = _run("retire", str(tmp_path / "ev"), WORKER, WORK, "spa")
    assert done.returncode == 1
    assert done.stdout.strip() == ""
    assert "unverified" in done.stderr


def test_missing_assignment_evidence_blocks_retirement(tmp_path: Path) -> None:
    _write(tmp_path / "ev", _evidence())
    (tmp_path / "ev" / "effective.json").unlink()
    done = _run("retire", str(tmp_path / "ev"), WORKER, WORK, "spa")
    assert (done.returncode, done.stdout.strip()) == (1, "")
    assert "unverified" in done.stderr
