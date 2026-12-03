"""The supplier-resolution use case and its job wiring, without a database (SPA-08)."""

import logging
from collections.abc import Sequence
from dataclasses import dataclass, field
from uuid import UUID, uuid4

import pytest

from spa import jobs
from spa.app.ingest import CommitUnknownError, TenantInactiveError
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode, WindowState
from spa.app.suppliers import (
    CHUNK,
    Counts,
    Named,
    Outcome,
    Resolver,
    RuleMismatchError,
    Spelling,
    VersionNames,
    VersionNotVerifiedError,
    Written,
    counts,
    keyed,
)
from spa.domain.supplier_names import fingerprint
from tests.ingest_fixtures import MARKER

TENANT = UUID("00000000-0000-4000-8000-0000000007a1")
OPEN = Gate(LocalOpenWindow(), RunMode.NORMAL)


@dataclass
class FakeStore:
    names_result: VersionNames | Exception
    chunks: list[list[Spelling]] = field(default_factory=list)
    lose: set[str] = field(default_factory=set)  # "write" or "complete": commit lost
    confirmed: bool = True
    published: Counts | None = None

    async def names(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> VersionNames:
        if isinstance(self.names_result, Exception):
            raise self.names_result
        return self.names_result

    async def write(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, chunk: Sequence[Spelling]
    ) -> Written:
        self.chunks.append(list(chunk))
        if "write" in self.lose:
            raise CommitUnknownError
        return Written(len(chunk), len(chunk), len(chunk))

    async def confirm(self, tenant_id: UUID, rule: str, chunk: Sequence[Spelling]) -> bool:
        return self.confirmed

    async def complete(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, fp: str, c: Counts
    ) -> bool:
        self.published = c
        if "complete" in self.lose:
            raise CommitUnknownError
        return True

    async def completed(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> Counts | None:
        return self.published

    async def backlog(self, tenant_id: UUID, rule: str, limit: int) -> list[UUID]:
        return []


def names(*spellings: tuple[str, int, int], absent: int = 0) -> VersionNames:
    return VersionNames(tuple(Named(*s) for s in spellings), absent, resolved=False)


def resolver(store: FakeStore, gate: Gate = OPEN) -> Resolver:
    return Resolver(store, gate, fingerprint())


async def test_counts_separate_resolved_excluded_and_exact_only_spellings() -> None:
    spellings = [
        keyed("Acme Ltd", 1, 3),
        keyed("...", 2, 2),  # no letter or digit
        keyed("\uff21cme", 3, 1),  # exact-only, resolved
    ]
    assert counts(spellings, absent_payments=4) == Counts(6, 4, 3, 2, 1, 1, 4, 2)


async def test_spellings_are_written_in_chunks_of_at_most_5000() -> None:
    store = FakeStore(names(*((f"Name {i:05d}", i + 1, 1) for i in range(CHUNK + 1))))
    result = await resolver(store).run(TENANT, uuid4())
    assert result.outcome is Outcome.RESOLVED
    assert [len(c) for c in store.chunks] == [CHUNK, 1]
    assert result.chunks == 2


async def test_a_version_with_no_names_publishes_without_writing_a_chunk() -> None:
    store = FakeStore(names(absent=3))
    result = await resolver(store).run(TENANT, uuid4())
    assert result.outcome is Outcome.RESOLVED
    assert (store.chunks, store.published) == ([], Counts(0, 3, 0, 0, 0, 0, 0, 0))


async def test_an_already_published_version_writes_nothing() -> None:
    store = FakeStore(VersionNames((), 0, resolved=True))
    assert (await resolver(store).run(TENANT, uuid4())).outcome is Outcome.ALREADY_RESOLVED
    assert store.chunks == []


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (VersionNotVerifiedError(), Outcome.NOT_VERIFIED),
        (TenantInactiveError(), Outcome.TENANT_INACTIVE),
        (RuleMismatchError(), Outcome.RULE_MISMATCH),
        (RuntimeError(MARKER), Outcome.FAILED),
    ],
)
async def test_refusals_are_outcomes_and_never_log_a_message(
    error: Exception, outcome: Outcome, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    result = await resolver(FakeStore(error)).run(TENANT, uuid4())
    assert result.outcome is outcome
    assert MARKER not in caplog.text


async def test_names_and_keys_never_reach_the_log(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await resolver(FakeStore(names((MARKER, 1, 1)))).run(TENANT, uuid4())
    assert MARKER not in caplog.text
    assert MARKER.lower() not in caplog.text


async def test_a_lost_chunk_commit_that_confirms_continues_without_invented_counts() -> None:
    store = FakeStore(names(("Acme Ltd", 1, 1)), lose={"write"})
    result = await resolver(store).run(TENANT, uuid4())
    assert result.outcome is Outcome.RESOLVED
    assert (result.keys_created, result.aliases_created) == (None, None)
    assert len(store.chunks) == 1  # never replayed


async def test_a_lost_chunk_commit_that_doesnt_confirm_stops_as_unknown() -> None:
    store = FakeStore(names(("Acme Ltd", 1, 1)), lose={"write"}, confirmed=False)
    result = await resolver(store).run(TENANT, uuid4())
    assert result.outcome is Outcome.UNKNOWN
    assert (len(store.chunks), store.published) == (1, None)


async def test_a_lost_completion_is_read_back_and_must_match() -> None:
    store = FakeStore(names(("Acme Ltd", 1, 1)), lose={"complete"})
    assert (await resolver(store).run(TENANT, uuid4())).outcome is Outcome.RESOLVED


async def test_an_unfrozen_rule_and_a_closed_window_write_nothing() -> None:
    store = FakeStore(names(("Acme Ltd", 1, 1)))
    unfrozen = Resolver(store, OPEN, None)
    assert (await unfrozen.run(TENANT, uuid4())).outcome is Outcome.RULE_NOT_FROZEN

    class Closed:
        async def current(self) -> WindowState:
            return WindowState.CLOSED

    closed = await resolver(store, Gate(Closed(), RunMode.NORMAL)).run(TENANT, uuid4())
    assert closed.outcome is Outcome.WINDOW_CLOSED
    assert store.chunks == []


async def test_the_backlog_limit_is_bounded() -> None:
    with pytest.raises(ValueError, match="between 1 and 100"):
        await resolver(FakeStore(names())).backlog(TENANT, 101)


# --- Job wiring ---

TENANT_TEXT = str(TENANT)


def test_resolve_takes_a_manifest_or_a_bounded_limit() -> None:
    manifest = str(uuid4())
    assert jobs.parse_args(["resolve", "--tenant", TENANT_TEXT]).limit == 24
    assert jobs.parse_args(["resolve", "--tenant", TENANT_TEXT, "--manifest", manifest]).manifest
    for argv in (
        ["resolve"],
        ["resolve", "--tenant", TENANT_TEXT, "--limit", "0"],
        ["resolve", "--tenant", TENANT_TEXT, "--limit", "101"],
        ["resolve", "--tenant", TENANT_TEXT, "--manifest", manifest, "--limit", "5"],
        ["resolve", "--tenant", TENANT_TEXT, "--no-resolve"],
        ["prune", "--limit", "5"],
    ):
        with pytest.raises(SystemExit):
            jobs.parse_args(argv)
    normalize = ["normalize", "--tenant", TENANT_TEXT, "--manifest", manifest, "--no-resolve"]
    assert jobs.parse_args(normalize).no_resolve is True


async def test_skipping_or_publishing_resolution_succeeds_and_anything_else_fails() -> None:
    manifest = uuid4()
    assert await jobs.resolve(None, TENANT, manifest) == 0
    published = FakeStore(names(("Acme Ltd", 1, 1)))
    assert await jobs.resolve(resolver(published), TENANT, manifest) == 0
    refused = FakeStore(VersionNotVerifiedError())
    assert await jobs.resolve(resolver(refused), TENANT, manifest) == 1
