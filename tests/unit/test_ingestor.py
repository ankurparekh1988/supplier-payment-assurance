"""The ingestion use case with in-memory ports: failure recording and run ownership."""

import hashlib
import logging
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from uuid import UUID, uuid4

import pytest

from spa.adapters.councils.leeds import SPEC
from spa.app.ingest import (
    CommitUnknownError,
    Download,
    IngestFailedError,
    Ingestor,
    NotModified,
    Observation,
    Outcome,
    Reason,
    RunExpiredError,
    RunNotOwnedError,
    RunState,
    Staged,
    StageRequest,
    Started,
    TenantInactiveError,
)
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode, WindowState
from tests.ingest_fixtures import MARKER, month

TENANT = UUID("00000000-0000-4000-8000-0000000006a1")
SEPTEMBER = date(2026, 9, 1)
URL = "https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv"
BODY = month(3)


def download(body: bytes = BODY) -> Download:
    return Download(
        "September 2026",
        URL,
        URL,
        body,
        hashlib.sha256(body).hexdigest(),
        '"v1"',
        None,
        datetime.now(UTC),
    )


@dataclass
class FakeSource:
    result: Download | NotModified | IngestFailedError = field(default_factory=download)
    conditionals: list[Observation | None] = field(default_factory=list)
    spec = SPEC

    async def fetch(self, period: date, conditional: Observation | None) -> Download | NotModified:
        self.conditionals.append(conditional)
        if isinstance(self.result, IngestFailedError):
            raise self.result
        return self.result


@dataclass
class FakeStore:
    latest: Observation | None = None
    stage_error: Exception | None = None
    not_modified_error: Exception | None = None
    reread: Outcome = Outcome.RUNNING
    reread_reason: Reason | None = None
    fail_records: bool = True
    calls: list[str] = field(default_factory=list)
    failed: list[Reason] = field(default_factory=list)
    observed: list[tuple[str | None, int | None]] = field(default_factory=list)
    staged: list[StageRequest] = field(default_factory=list)
    run_id: UUID = field(default_factory=uuid4)

    async def start(self, tenant_id: UUID, source: str, period: date, force: bool) -> Started:
        self.calls.append("start")
        return Started(self.run_id, self.latest)

    async def stage(self, request: StageRequest) -> Staged:
        self.calls.append("stage")
        if self.stage_error is not None:
            raise self.stage_error
        self.staged.append(request)
        return Staged(Outcome.STAGED_NEW_VERSION, uuid4(), 1)

    async def not_modified(
        self, tenant_id: UUID, run_id: UUID, source: str, period: date, seen: NotModified
    ) -> None:
        self.calls.append("not_modified")
        if self.not_modified_error is not None:
            raise self.not_modified_error

    async def fail(
        self, tenant_id: UUID, run_id: UUID, reason: Reason, url: str | None, status: int | None
    ) -> bool:
        self.calls.append("fail")
        self.failed.append(reason)
        self.observed.append((url, status))
        return self.fail_records

    async def outcome(self, tenant_id: UUID, run_id: UUID) -> RunState:
        self.calls.append("outcome")
        return RunState(self.reread, None, self.reread_reason)


class Window:
    def __init__(self, states: list[WindowState]) -> None:
        self._states = states

    async def current(self) -> WindowState:
        return self._states.pop(0)


def ingestor(source: FakeSource, store: FakeStore, gate: Gate | None = None) -> Ingestor:
    return Ingestor(source, store, gate or Gate(LocalOpenWindow(), RunMode.NORMAL))


async def test_a_file_is_parsed_and_staged() -> None:
    store = FakeStore()
    result = await ingestor(FakeSource(), store).run(TENANT, SEPTEMBER)
    assert result.ok and result.outcome is Outcome.STAGED_NEW_VERSION
    assert result.rows == 3 and result.staging_seconds is not None
    [request] = store.staged
    assert request.byte_size == len(BODY) and request.parsed.encoding == "utf-8"  # ASCII


async def test_a_fetch_failure_is_recorded_with_its_reason() -> None:
    store = FakeStore()
    source = FakeSource(IngestFailedError(Reason.LICENCE_CHANGED))
    result = await ingestor(source, store).run(TENANT, SEPTEMBER)
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.LICENCE_CHANGED)
    assert store.failed == [Reason.LICENCE_CHANGED] and "stage" not in store.calls


async def test_a_parse_failure_is_recorded_and_nothing_is_staged() -> None:
    store = FakeStore()
    result = await ingestor(FakeSource(download(b"\x81")), store).run(TENANT, SEPTEMBER)
    assert result.reason is Reason.UNDECODABLE and "stage" not in store.calls
    assert store.observed == [(URL, 200)]  # the known URL and status, never content


async def test_not_modified_finishes_the_run_without_staging() -> None:
    store = FakeStore()
    seen = NotModified(URL, '"v1"', uuid4())
    result = await ingestor(FakeSource(seen), store).run(TENANT, SEPTEMBER)
    assert (result.outcome, result.manifest_id) == (Outcome.NOT_MODIFIED, seen.manifest_id)
    assert store.calls == ["start", "not_modified"]


async def test_force_fetch_never_offers_the_observation() -> None:
    latest = Observation(URL, '"v1"', uuid4())
    source = FakeSource()
    await ingestor(source, FakeStore(latest=latest)).run(TENANT, SEPTEMBER, force_fetch=True)
    await ingestor(source, FakeStore(latest=latest)).run(TENANT, SEPTEMBER)
    assert source.conditionals == [None, latest]


async def test_an_unknown_commit_that_stays_unresolved_is_left_running() -> None:
    store = FakeStore(stage_error=CommitUnknownError(), reread=Outcome.RUNNING)
    result = await ingestor(FakeSource(), store).run(TENANT, SEPTEMBER)
    assert result.outcome is Outcome.RUNNING and not result.ok
    assert "fail" not in store.calls  # never recorded as a failure


async def test_an_unknown_commit_that_committed_is_reported_as_committed() -> None:
    store = FakeStore(stage_error=CommitUnknownError(), reread=Outcome.STAGED_NEW_VERSION)
    result = await ingestor(FakeSource(), store).run(TENANT, SEPTEMBER)
    assert result.ok and "fail" not in store.calls


async def test_a_run_another_run_abandoned_records_nothing_more() -> None:
    store = FakeStore(
        stage_error=RunNotOwnedError(), reread=Outcome.FAILED, reread_reason=Reason.ABANDONED
    )
    result = await ingestor(FakeSource(), store).run(TENANT, SEPTEMBER)
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.ABANDONED)
    assert "fail" not in store.calls


async def test_a_failure_on_a_finished_run_reports_the_recorded_outcome() -> None:
    # The run committed elsewhere first: its success stands, with no conflicting reason.
    store = FakeStore(
        stage_error=RunExpiredError(), fail_records=False, reread=Outcome.STAGED_NEW_VERSION
    )
    result = await ingestor(FakeSource(), store).run(TENANT, SEPTEMBER)
    assert (result.outcome, result.reason) == (Outcome.STAGED_NEW_VERSION, None)


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (RunExpiredError(), Reason.RUN_EXPIRED),
        (TenantInactiveError(), Reason.TENANT_INACTIVE),
        (ConnectionError("db"), Reason.DATABASE_ERROR),
    ],
)
async def test_a_known_rollback_is_recorded_as_a_failure(error: Exception, reason: Reason) -> None:
    store = FakeStore(stage_error=error)
    result = await ingestor(FakeSource(), store).run(TENANT, SEPTEMBER)
    assert result.reason is reason and store.failed == [reason]


async def test_the_window_closing_before_staging_stages_nothing() -> None:
    store = FakeStore()
    gate = Gate(Window([WindowState.OPEN, WindowState.CLOSING]), RunMode.NORMAL)
    result = await ingestor(FakeSource(), store, gate).run(TENANT, SEPTEMBER)
    assert result.reason is Reason.WINDOW_CLOSED and "stage" not in store.calls


# --- A 304 finishes under the same checks as staging (R28-02) ---


def _seen() -> NotModified:
    return NotModified(URL, '"v1"', uuid4())


async def test_the_window_closing_during_a_conditional_fetch_records_nothing_unchanged() -> None:
    store = FakeStore()
    gate = Gate(Window([WindowState.OPEN, WindowState.CLOSING]), RunMode.NORMAL)
    result = await ingestor(FakeSource(_seen()), store, gate).run(TENANT, SEPTEMBER)
    assert result.reason is Reason.WINDOW_CLOSED and "not_modified" not in store.calls
    assert store.observed == [(URL, 304)]


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (RunExpiredError(), Reason.RUN_EXPIRED),
        (TenantInactiveError(), Reason.TENANT_INACTIVE),
        (ConnectionError("db"), Reason.DATABASE_ERROR),
    ],
)
async def test_a_refused_304_is_recorded_as_a_failure(error: Exception, reason: Reason) -> None:
    store = FakeStore(not_modified_error=error)
    result = await ingestor(FakeSource(_seen()), store).run(TENANT, SEPTEMBER)
    assert (result.outcome, result.reason) == (Outcome.FAILED, reason)


async def test_a_304_on_an_abandoned_run_reports_the_abandonment() -> None:
    store = FakeStore(
        not_modified_error=RunNotOwnedError(), reread=Outcome.FAILED, reread_reason=Reason.ABANDONED
    )
    result = await ingestor(FakeSource(_seen()), store).run(TENANT, SEPTEMBER)
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.ABANDONED)
    assert "fail" not in store.calls


@pytest.mark.parametrize("recorded", [Outcome.NOT_MODIFIED, Outcome.RUNNING])
async def test_a_304_whose_commit_is_unknown_is_reread(recorded: Outcome) -> None:
    store = FakeStore(not_modified_error=CommitUnknownError(), reread=recorded)
    result = await ingestor(FakeSource(_seen()), store).run(TENANT, SEPTEMBER)
    assert result.outcome is recorded and "fail" not in store.calls


async def test_a_period_must_be_a_month() -> None:
    with pytest.raises(ValueError, match="first day"):
        await ingestor(FakeSource(), FakeStore()).run(TENANT, date(2026, 9, 2))


async def test_logs_carry_no_field_values(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await ingestor(FakeSource(), FakeStore()).run(TENANT, SEPTEMBER)
    failing = FakeStore(stage_error=ConnectionError(MARKER))
    await ingestor(FakeSource(), failing).run(TENANT, SEPTEMBER)
    assert "ingest.finished" in caplog.text
    assert MARKER not in caplog.text
