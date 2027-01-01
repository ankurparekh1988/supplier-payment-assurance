"""List versions and activation (SPA-17 AC2): replay, newer, invalid, no rollback."""

from datetime import date

import pytest

from spa.adapters.uksl import parse_file
from spa.app.sanctions import Invalid, ListLoader, SchemaFile
from spa.app.screening import Reason
from spa.domain.sanctions import Action, LoadState, decide
from tests.unit.sanction_memory import MemorySanctionStore
from tests.unit.uksl_xml import SCHEMA, sample

XSD = SchemaFile("fixtures/SanctionsListSchema-4.33.3.xsd", SCHEMA.read_bytes())
A_28 = sample("28/12/2026").xml()
C_27 = sample("27/12/2026").xml()
D_30 = sample("30/12/2026").xml()
# Valid XML that fails its schema, dated 29 Dec.
B_29 = sample("29/12/2026").xml().replace(b"<DesignationSource>UK</DesignationSource>", b"", 1)
# A readable schema that rejects every list file.
REJECTING = SchemaFile(
    "rejecting.xsd",
    b'<xs:schema xmlns:xs="http://www.w3.org/2001/XMLSchema"><xs:element name="Other"/>'
    b"</xs:schema>",
)


def loader(store: MemorySanctionStore) -> ListLoader:
    return ListLoader(store, parse_file)


async def test_no_load_at_all_is_no_active_list() -> None:
    assert (await MemorySanctionStore().active()).reason is Reason.NO_ACTIVE_LIST


async def test_a_valid_file_activates_with_its_schema_path_recorded() -> None:
    store = MemorySanctionStore()
    outcome = await loader(store).load(A_28, XSD)
    assert (outcome.action, outcome.sequence, outcome.entries) == (Action.ACTIVATED, 1, 3)
    assert (store.attempts[0].validation, store.attempts[0].schema_path) == (
        "PUBLISHED_SCHEMA", XSD.path,
    )  # fmt: skip
    active = await store.active()
    assert (active.list_id, active.generated) == (outcome.list_id, date(2026, 12, 28))


async def test_field_only_validation_is_recorded_as_such() -> None:
    store = MemorySanctionStore()
    await loader(store).load(A_28, None)
    assert (store.attempts[0].validation, store.attempts[0].schema_path) == ("FIELDS_ONLY", None)


async def test_replaying_the_active_file_writes_nothing() -> None:
    store = MemorySanctionStore()
    first = await loader(store).load(A_28, XSD)
    again = await loader(store).load(A_28, XSD)
    assert (again.action, again.list_id) == (Action.NOOP, first.list_id)
    assert len(store.attempts) == 1 and len(store.versions) == 1


@pytest.mark.parametrize("first", [XSD, None], ids=["published schema", "fields only"])
async def test_the_active_file_failing_its_schema_fails_and_a_valid_replay_reactivates(
    first: SchemaFile | None,
) -> None:
    store = MemorySanctionStore()
    a = await loader(store).load(A_28, first)
    failed = await loader(store).load(A_28, REJECTING)
    assert (failed.action, failed.sequence, failed.list_id) == (Action.FAILED, 2, None)
    assert failed.reason is Invalid.SCHEMA
    assert (await store.active()).reason is Reason.LIST_INVALID
    again = await loader(store).load(A_28, XSD)
    assert (again.action, again.list_id, again.sequence) == (Action.REACTIVATED, a.list_id, 3)
    assert len(store.versions) == 1  # no duplicate entries
    assert (await loader(store).load(A_28, XSD)).action is Action.NOOP


async def test_a_newer_file_is_a_new_version() -> None:
    store = MemorySanctionStore()
    first = await loader(store).load(A_28, XSD)
    newer = await loader(store).load(D_30, XSD)
    assert newer.action is Action.ACTIVATED and newer.list_id != first.list_id
    assert (await store.active()).list_id == newer.list_id


@pytest.mark.parametrize(
    "bad",
    [
        A_28[: len(A_28) // 2],
        A_28.replace(b"<UniqueID>SYN0002</UniqueID>", b"", 1),
        A_28.replace(
            b'<?xml version="1.0" encoding="utf-8"?>\n',
            b'<?xml version="1.0" encoding="utf-8"?>\n<!DOCTYPE d [<!ENTITY x SYSTEM "file:///x">]>',
        ),
    ],
    ids=["truncated", "missing Unique ID", "XXE"],
)
async def test_an_invalid_file_records_a_failed_attempt_and_activates_nothing(bad: bytes) -> None:
    store = MemorySanctionStore()
    outcome = await loader(store).load(bad, XSD)
    assert (outcome.action, outcome.sequence, outcome.list_id) == (Action.FAILED, 1, None)
    assert store.versions == []
    assert (await store.active()).reason is Reason.LIST_INVALID


async def test_an_old_success_never_masks_a_newer_failure_and_nothing_rolls_back() -> None:
    store = MemorySanctionStore()
    a = await loader(store).load(A_28, XSD)
    failed = await loader(store).load(B_29, XSD)
    assert failed.action is Action.FAILED
    assert (await store.active()).reason is Reason.LIST_INVALID
    assert [v.list_id for v in store.versions] == [a.list_id]  # A kept as evidence
    # An older file is refused with no attempt row; the list stays invalid.
    refused = await loader(store).load(C_27, XSD)
    assert (refused.action, refused.sequence) == (Action.REFUSED_STALE, None)
    assert len(store.attempts) == 2
    assert (await store.active()).reason is Reason.LIST_INVALID
    # A's own file is validated again and becomes active, with no new entries.
    again = await loader(store).load(A_28, XSD)
    assert (again.action, again.list_id, again.sequence) == (Action.REACTIVATED, a.list_id, 3)
    assert len(store.versions) == 1
    assert (await store.active()).list_id == a.list_id


async def test_a_newer_valid_file_also_ends_the_invalid_state() -> None:
    store = MemorySanctionStore()
    await loader(store).load(A_28, XSD)
    await loader(store).load(B_29, XSD)
    newer = await loader(store).load(D_30, XSD)
    assert newer.action is Action.ACTIVATED
    assert (await store.active()).list_id == newer.list_id


async def test_an_older_file_is_refused_while_a_newer_one_is_active() -> None:
    store = MemorySanctionStore()
    await loader(store).load(A_28, XSD)
    refused = await loader(store).load(C_27, XSD)
    assert refused.action is Action.REFUSED_STALE and len(store.attempts) == 1


@pytest.mark.parametrize(
    ("state", "sha", "generated", "valid", "expected"),
    [
        (LoadState(), "a", date(2026, 12, 28), True, Action.ACTIVATED),
        (LoadState(), "a", None, False, Action.FAILED),
        (LoadState("a", True, "a", date(2026, 12, 28)), "a", date(2026, 12, 28), True,
         Action.NOOP),
        # Only a replay that validates is a no-op: the active file failing is a failure.
        (LoadState("a", True, "a", date(2026, 12, 28)), "a", date(2026, 12, 28), False,
         Action.FAILED),
        (LoadState("b", False, "a", date(2026, 12, 28)), "a", date(2026, 12, 28), True,
         Action.REACTIVATED),
        (LoadState("b", False, "a", date(2026, 12, 28)), "a", date(2026, 12, 28), False,
         Action.FAILED),
        # The same date is not later: refused, even when valid.
        (LoadState("a", True, "a", date(2026, 12, 28)), "c", date(2026, 12, 28), True,
         Action.REFUSED_STALE),
        # A stale file that is also invalid is still only refused: no attempt, no change.
        (LoadState("a", True, "a", date(2026, 12, 28)), "c", date(2026, 12, 1), False,
         Action.REFUSED_STALE),
        # An unreadable date can't be proved stale: a failed attempt.
        (LoadState("a", True, "a", date(2026, 12, 28)), "c", None, False, Action.FAILED),
    ],
)  # fmt: skip
def test_the_load_rule(
    state: LoadState, sha: str, generated: date | None, valid: bool, expected: Action
) -> None:
    assert decide(state, sha, generated, valid) is expected
