"""The normalization use case and its job wiring, with a fake store (R31-M05, Q1)."""

import logging
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from uuid import UUID

import pytest

from spa import jobs
from spa.adapters.councils.leeds_mapping import LeedsMapping
from spa.app.ingest import CommitUnknownError, Outcome, Record, RunResult, TenantInactiveError
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode, WindowState
from spa.app.normalize import (
    Classifier,
    Normalizer,
    Recorded,
    StagingIncompleteError,
    Verified,
    Version,
    VersionDeletedError,
    VersionExpiredError,
    VersionNotFoundError,
    VersionState,
)
from spa.app.normalize import Outcome as Normalized
from tests.ingest_fixtures import MARKER, row

TENANT = UUID("00000000-0000-4000-8000-0000000009a1")
MANIFEST = UUID("00000000-0000-4000-8000-0000000009b1")
VERSION = Version(TENANT, MANIFEST, "leeds-spending", date(2026, 9, 1), "a" * 64, 3)
MAPPING = LeedsMapping(frozenset({"REDACTED"}))


def _records() -> list[Record]:
    bad = row(3, amount="12,00")
    bad[13] = MARKER
    return [Record(1, 2, tuple(row(1))), Record(2, 3, tuple(row(2))), Record(3, 4, tuple(bad))]


@dataclass
class FakeStore:
    """Runs the classifier like the real store; raises or records as told."""

    raises: Exception | None = None
    already: bool = False
    lose_commit: bool = False
    recorded_state: Recorded | Exception = field(
        default_factory=lambda: Recorded(VersionState.STAGED)
    )
    calls: int = 0

    async def normalize(
        self, tenant_id: UUID, manifest_id: UUID, classifier: Classifier
    ) -> Verified:
        self.calls += 1
        if self.raises is not None:
            raise self.raises
        if self.already:
            return Verified(2, 1, "leeds-normalizer/1", already=True)
        records = _records()
        normalizer = await classifier.prepare(VERSION, records)
        outcomes = await classifier.classify(VERSION, records)
        if self.lose_commit:
            raise CommitUnknownError
        return Verified(len(outcomes.accepted), len(outcomes.rejected), normalizer)

    async def recorded(self, tenant_id: UUID, manifest_id: UUID) -> Recorded:
        if isinstance(self.recorded_state, Exception):
            raise self.recorded_state
        return self.recorded_state


class _Window:
    def __init__(self, *states: WindowState) -> None:
        self._states = list(states)

    async def current(self) -> WindowState:
        return self._states.pop(0) if len(self._states) > 1 else self._states[0]


def _normalizer(store: FakeStore, window: Any = None) -> Normalizer:
    gate = Gate(window or LocalOpenWindow(), RunMode.NORMAL)
    return Normalizer(store, gate, {MAPPING.source: MAPPING})


async def test_a_version_is_normalized_and_its_rejections_counted() -> None:
    result = await _normalizer(FakeStore()).run(TENANT, MANIFEST)
    assert (result.outcome, result.rows_normalized, result.rows_rejected) == (
        Normalized.NORMALIZED,
        2,
        1,
    )
    assert result.rejections == {"INVALID_FORMAT:amount": 1}
    assert result.ok and result.seconds is not None


async def test_an_already_normalized_version_is_a_no_op() -> None:
    result = await _normalizer(FakeStore(already=True)).run(TENANT, MANIFEST)
    assert (result.outcome, result.rows_normalized, result.rejections) == (
        Normalized.ALREADY_NORMALIZED,
        2,
        {},
    )
    assert result.ok


@pytest.mark.parametrize(
    ("error", "outcome"),
    [
        (VersionNotFoundError(), Normalized.NOT_FOUND),
        (VersionExpiredError(), Normalized.EXPIRED),
        (VersionDeletedError(), Normalized.DELETED_UNVERIFIED),
        (StagingIncompleteError(), Normalized.INCOMPLETE_STAGING),
        (TenantInactiveError(), Normalized.TENANT_INACTIVE),
        (ConnectionError("detail-marker-5d1c"), Normalized.FAILED),
    ],
)
async def test_refusals_map_to_outcomes_that_aren_t_success(
    error: Exception, outcome: Normalized, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.INFO):
        result = await _normalizer(FakeStore(raises=error)).run(TENANT, MANIFEST)
    assert result.outcome is outcome and not result.ok
    assert "detail-marker-5d1c" not in caplog.text


async def test_a_closed_window_refuses_before_any_transaction() -> None:
    store = FakeStore()
    result = await _normalizer(store, _Window(WindowState.CLOSED)).run(TENANT, MANIFEST)
    assert result.outcome is Normalized.WINDOW_CLOSED and store.calls == 0


async def test_a_window_that_closes_under_the_locks_refuses() -> None:
    window = _Window(WindowState.OPEN, WindowState.CLOSING)
    result = await _normalizer(FakeStore(), window).run(TENANT, MANIFEST)
    assert result.outcome is Normalized.WINDOW_CLOSED


async def test_a_source_without_a_mapping_is_refused() -> None:
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    result = await Normalizer(FakeStore(), gate, {}).run(TENANT, MANIFEST)
    assert result.outcome is Normalized.NO_MAPPING


async def test_a_redaction_like_name_needs_review_and_is_never_logged(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    def records() -> list[Record]:
        odd = row(1)
        odd[13] = "Redacted Name Zq"
        return [Record(1, 2, tuple(odd))]

    monkeypatch.setattr(f"{__name__}._records", records)
    with caplog.at_level(logging.INFO):
        result = await _normalizer(FakeStore()).run(TENANT, MANIFEST)
    assert result.outcome is Normalized.MAPPING_REVIEW_REQUIRED
    assert "normalize.mapping_review count=1" in caplog.text and "Zq" not in caplog.text


@pytest.mark.parametrize(
    ("recorded", "outcome"),
    [
        (
            Recorded(VersionState.VERIFIED, Verified(2, 1, "leeds-normalizer/1", True)),
            Normalized.NORMALIZED,
        ),
        (
            Recorded(VersionState.VERIFIED_DELETED, Verified(2, 1, "leeds-normalizer/1", True)),
            Normalized.NORMALIZED,
        ),  # pruned before the re-read: still a success
        (Recorded(VersionState.STAGED), Normalized.FAILED),  # not committed; retry
        (Recorded(VersionState.EXPIRED_UNVERIFIED), Normalized.DELETED_UNVERIFIED),
        (Recorded(VersionState.NOT_FOUND), Normalized.NOT_FOUND),
        (ConnectionError(), Normalized.UNKNOWN),  # unresolved: never a blind success
    ],
)
async def test_a_lost_commit_is_decided_by_the_recorded_state(
    recorded: Recorded | Exception, outcome: Normalized
) -> None:
    store = FakeStore(lose_commit=True, recorded_state=recorded)
    result = await _normalizer(store).run(TENANT, MANIFEST)
    assert result.outcome is outcome
    if outcome is Normalized.NORMALIZED:
        assert (result.rows_normalized, result.rows_rejected) == (2, 1)


async def test_success_logs_counts_and_codes_only(caplog: pytest.LogCaptureFixture) -> None:
    with caplog.at_level(logging.INFO):
        await _normalizer(FakeStore()).run(TENANT, MANIFEST)
    assert "outcome=NORMALIZED normalized=2 rejected=1 codes=INVALID_FORMAT:amount=1" in caplog.text
    assert MARKER not in caplog.text and "12,00" not in caplog.text


# --- The job: staging and normalization are separate outcomes (Q1) ---


@dataclass
class FakeNormalizer:
    result: Normalized = Normalized.NORMALIZED
    state: VersionState = VersionState.VERIFIED
    ran: list[UUID] = field(default_factory=list)

    async def run(self, tenant_id: UUID, manifest_id: UUID) -> Any:
        from spa.app.normalize import NormalizeResult

        self.ran.append(manifest_id)
        return NormalizeResult(manifest_id, self.result)

    async def recorded(self, tenant_id: UUID, manifest_id: UUID) -> Recorded:
        return Recorded(self.state)


def _ingested(outcome: Outcome, manifest: UUID | None = MANIFEST) -> RunResult:
    return RunResult(UUID(int=1), outcome, manifest_id=manifest)


@pytest.mark.parametrize(
    ("result", "status"),
    [
        (Normalized.NORMALIZED, 0),
        (Normalized.ALREADY_NORMALIZED, 0),
        (Normalized.WINDOW_CLOSED, 0),  # the window refusing is not a failure
        (Normalized.EXPIRED, 1),
        (Normalized.MAPPING_REVIEW_REQUIRED, 1),
        (Normalized.UNKNOWN, 1),
    ],
)
async def test_a_new_version_is_normalized_straight_after_staging(
    result: Normalized, status: int
) -> None:
    normalizer = FakeNormalizer(result)
    code = await jobs.after_ingest(normalizer, TENANT, _ingested(Outcome.STAGED_NEW_VERSION))  # type: ignore[arg-type]
    assert code == status and normalizer.ran == [MANIFEST]


@pytest.mark.parametrize("outcome", [Outcome.SAME_VERSION, Outcome.NOT_MODIFIED])
@pytest.mark.parametrize(
    ("state", "status"),
    [
        (VersionState.VERIFIED, 0),
        (VersionState.VERIFIED_DELETED, 0),
        (VersionState.STAGED, 1),  # pending: reported with the retry command
        (VersionState.EXPIRED_UNVERIFIED, 1),
    ],
)
async def test_an_unchanged_version_is_reported_never_renormalized(
    outcome: Outcome, state: VersionState, status: int, caplog: pytest.LogCaptureFixture
) -> None:
    normalizer = FakeNormalizer(state=state)
    with caplog.at_level(logging.WARNING):
        code = await jobs.after_ingest(normalizer, TENANT, _ingested(outcome))  # type: ignore[arg-type]
    assert code == status and normalizer.ran == []
    if state is VersionState.STAGED:
        assert f"--tenant {TENANT} --manifest {MANIFEST}" in caplog.text


async def test_a_failed_import_normalizes_nothing() -> None:
    normalizer = FakeNormalizer()
    failed = RunResult(UUID(int=1), Outcome.FAILED)
    assert await jobs.after_ingest(normalizer, TENANT, failed) == 1  # type: ignore[arg-type]
    assert normalizer.ran == []


def test_normalize_arguments_are_parsed() -> None:
    args = jobs.parse_args(["normalize", "--tenant", str(TENANT), "--manifest", str(MANIFEST)])
    assert (args.command, args.tenant, args.manifest) == ("normalize", TENANT, MANIFEST)


@pytest.mark.parametrize(
    "argv",
    [
        ["normalize", "--tenant", str(TENANT)],  # no version
        ["normalize", "--manifest", str(MANIFEST)],  # no tenant
        ["normalize", "leeds", "--tenant", str(TENANT), "--manifest", str(MANIFEST)],
        ["normalize", "--tenant", str(TENANT), "--manifest", str(MANIFEST), "--period", "2026-09"],
        [
            "ingest",
            "leeds",
            "--tenant",
            str(TENANT),
            "--period",
            "2026-09",
            "--manifest",
            str(MANIFEST),
        ],
        ["prune", "--manifest", str(MANIFEST)],
    ],
)
def test_bad_normalize_arguments_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.parse_args(argv)
    assert caught.value.code == 2


def test_the_leeds_mapping_is_wired_for_its_source() -> None:
    assert set(jobs.MAPPINGS) == {"leeds-spending"}
