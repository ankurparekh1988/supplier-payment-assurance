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
    Completion,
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
    published: Completion | None = None
    winner: bool = False  # another run already published: complete() inserts nothing
    readback: Completion | Exception | str | None = "published"  # what completed() returns
    inactive_after: int | None = None  # chunks written before the tenant is suspended
    completions: int = 0
    reads: int = 0

    async def names(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> VersionNames:
        if isinstance(self.names_result, Exception):
            raise self.names_result
        return self.names_result

    async def write(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, chunk: Sequence[Spelling]
    ) -> Written:
        if self.inactive_after is not None and len(self.chunks) >= self.inactive_after:
            raise TenantInactiveError
        self.chunks.append(list(chunk))
        if "write" in self.lose:
            raise CommitUnknownError
        return Written(len(chunk), len(chunk), len(chunk))

    async def confirm(self, tenant_id: UUID, rule: str, chunk: Sequence[Spelling]) -> bool:
        return self.confirmed

    async def complete(
        self, tenant_id: UUID, manifest_id: UUID, rule: str, fp: str, c: Counts
    ) -> bool:
        self.completions += 1
        if self.winner:
            return False
        self.published = Completion(fp, c)
        if "complete" in self.lose:
            raise CommitUnknownError
        return True

    async def completed(self, tenant_id: UUID, manifest_id: UUID, rule: str) -> Completion | None:
        self.reads += 1
        if isinstance(self.readback, Exception):
            raise self.readback
        return self.published if isinstance(self.readback, str) else self.readback

    async def backlog(self, tenant_id: UUID, rule: str, limit: int) -> list[UUID]:
        return []


def names(*spellings: tuple[str, int, int], absent: int = 0) -> VersionNames:
    return VersionNames(tuple(Named(*s) for s in spellings), absent, resolved=False)


def resolver(store: FakeStore, gate: Gate = OPEN) -> Resolver:
    return Resolver(store, gate, fingerprint())


ACME = Counts(1, 0, 1, 1, 0, 0, 1, 0)  # what one "Acme Ltd" payment resolves to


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
    assert store.chunks == []
    assert store.published == Completion(fingerprint(), Counts(0, 3, 0, 0, 0, 0, 0, 0))


async def test_an_already_published_version_writes_nothing() -> None:
    store = FakeStore(VersionNames((), 0, resolved=True), published=Completion(fingerprint(), ACME))
    result = await resolver(store).run(TENANT, uuid4())
    assert (result.outcome, result.counts) == (Outcome.ALREADY_RESOLVED, ACME)
    assert (store.chunks, store.completions) == ([], 0)


# --- The completion record must be read back as this rule's (R50-01) ---

WRONG = Completion("f" * 64, ACME)  # well formed, but not the running rule's
UNREADABLE = RuntimeError(MARKER)


@pytest.mark.parametrize(
    ("readback", "outcome"),
    [(None, Outcome.UNKNOWN), (WRONG, Outcome.RULE_MISMATCH), (UNREADABLE, Outcome.UNKNOWN)],
    ids=["missing", "other_fingerprint", "unreadable"],
)
async def test_an_already_published_version_is_success_only_if_its_record_reads_back(
    readback: Completion | Exception | None, outcome: Outcome, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    store = FakeStore(VersionNames((), 0, resolved=True), readback=readback)
    result = await resolver(store).run(TENANT, uuid4())
    assert (result.outcome, result.counts, result.ok) == (outcome, None, False)
    assert (store.chunks, store.completions, store.reads) == ([], 0, 1)
    assert MARKER not in caplog.text


@pytest.mark.parametrize(
    ("readback", "outcome"),
    [
        ("winner", Outcome.ALREADY_RESOLVED),
        (None, Outcome.UNKNOWN),
        (WRONG, Outcome.RULE_MISMATCH),
        (Completion(fingerprint(), Counts(2, 0, 1, 1, 0, 0, 2, 0)), Outcome.RULE_MISMATCH),
        (UNREADABLE, Outcome.UNKNOWN),
    ],
    ids=["same_record", "missing", "other_fingerprint", "other_counts", "unreadable"],
)
async def test_a_duplicate_completion_reads_the_winner_once_and_must_match_it(
    readback: Completion | Exception | str | None, outcome: Outcome
) -> None:
    store = FakeStore(names(("Acme Ltd", 1, 1)), winner=True)
    store.readback = Completion(fingerprint(), ACME) if readback == "winner" else readback
    result = await resolver(store).run(TENANT, uuid4())
    assert result.outcome is outcome
    assert (store.completions, store.reads, len(store.chunks)) == (1, 1, 1)  # no replay


@pytest.mark.parametrize(
    ("readback", "outcome"),
    [
        ("published", Outcome.RESOLVED),
        (None, Outcome.UNKNOWN),
        (WRONG, Outcome.RULE_MISMATCH),
        (Completion(fingerprint(), Counts(2, 0, 1, 1, 0, 0, 2, 0)), Outcome.RULE_MISMATCH),
        (UNREADABLE, Outcome.UNKNOWN),
    ],
    ids=["committed", "missing", "other_fingerprint", "other_counts", "unreadable"],
)
async def test_a_lost_completion_is_read_back_once_and_must_match(
    readback: Completion | Exception | str | None, outcome: Outcome
) -> None:
    store = FakeStore(names(("Acme Ltd", 1, 1)), lose={"complete"}, readback=readback)
    result = await resolver(store).run(TENANT, uuid4())
    assert result.outcome is outcome
    assert (store.completions, store.reads) == (1, 1)  # never replayed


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


async def test_a_gate_or_tenant_change_between_chunks_stops_before_the_next_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("spa.app.suppliers.CHUNK", 1)
    spellings = [("Acme Ltd", 1, 1), ("Beta Plc", 2, 1), ("Gamma Ltd", 3, 1)]
    suspended = FakeStore(names(*spellings), inactive_after=1)
    result = await resolver(suspended).run(TENANT, uuid4())
    assert (result.outcome, result.chunks) == (Outcome.TENANT_INACTIVE, 1)
    assert (len(suspended.chunks), suspended.completions) == (1, 0)

    class ClosesAfterFirstChunk:
        checks = 0

        async def current(self) -> WindowState:
            self.checks += 1  # 1: before reading, 2: before chunk 1, 3: before chunk 2
            return WindowState.OPEN if self.checks <= 2 else WindowState.CLOSED

    closing = FakeStore(names(*spellings))
    gate = Gate(ClosesAfterFirstChunk(), RunMode.NORMAL)
    result = await resolver(closing, gate).run(TENANT, uuid4())
    assert (result.outcome, result.chunks) == (Outcome.WINDOW_CLOSED, 1)
    assert (len(closing.chunks), closing.completions) == (1, 0)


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
