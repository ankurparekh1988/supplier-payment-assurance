"""Ingestion against PostgreSQL 16 as the real worker login: versions, runs, atomicity."""

import asyncio
import dataclasses
import logging
import time
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text

from spa.adapters.councils.leeds import HEADER, SPEC
from spa.app.ingest import (
    CommitUnknownError,
    IngestFailedError,
    Ingestor,
    NotModified,
    Outcome,
    Parsed,
    Reason,
    Record,
    RunExpiredError,
    Staged,
    StageRequest,
    TenantInactiveError,
    parse,
)
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.db import context
from spa.db.ingest import PostgresIngestStore, advisory_key
from spa.db.outbox import bounded
from tests.ingest_fixtures import MARKER, csv_bytes, month, row
from tests.integration.db.ingest_env import (
    AUGUST,
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    TENANT_S,
    URL,
    Env,
    ScriptedSource,
    download,
    ingest_db,  # noqa: F401 - fixture
    ingest_env,  # noqa: F401 - fixture
)
from tests.integration.db.support import connect, expect_error, require_database

require_database()
pytestmark = pytest.mark.integration

DENIED = "42501"
CHECK = "23514"
FK = "23503"
RAISED = "P0001"
FILE_A = month(5)
FILE_B = month(6)


# --- Versions (planning acceptance; R27-M02) ---


async def test_the_same_file_twice_is_one_version(env: Env) -> None:
    first = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    second = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER, force_fetch=True)
    assert (first.outcome, first.version, first.rows) == (Outcome.STAGED_NEW_VERSION, 1, 5)
    assert (second.outcome, second.manifest_id) == (Outcome.SAME_VERSION, first.manifest_id)
    [manifest] = await env.manifests()
    assert (manifest.rows_read, manifest.rows_staged, manifest.status) == (5, 5, "STAGED")
    assert len(await env.rows(manifest.id)) == 5
    assert [a.action for a in await env.audits(manifest.id)] == ["source.version_staged"]


async def test_changed_bytes_at_the_same_url_are_a_new_version(env: Env) -> None:
    first = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    second = await env.ingestor(download(FILE_B, etag='"v2"')).run(TENANT_A, SEPTEMBER)
    assert (second.outcome, second.version) == (Outcome.STAGED_NEW_VERSION, 2)
    assert first.manifest_id is not None
    assert len(await env.rows(first.manifest_id)) == 5  # version 1 untouched
    assert [m.resource_url for m in await env.manifests()] == [URL, URL]


async def test_a_file_that_reverts_is_its_earlier_version(env: Env) -> None:
    a = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    await env.ingestor(download(FILE_B)).run(TENANT_A, SEPTEMBER)
    again = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    assert (again.outcome, again.manifest_id, again.version) == (
        Outcome.SAME_VERSION,
        a.manifest_id,
        1,
    )
    assert [m.version for m in await env.manifests()] == [1, 2]
    run = await env.run_row(again.run_id)
    assert (run.manifest_id, run.observed_sha256) == (a.manifest_id, a.sha256)


async def test_the_same_bytes_at_a_new_url_keep_the_original_url(env: Env) -> None:
    await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    moved = "https://datamillnorth.org/download/2gpp0/new/spending_2026_09.csv"
    again = await env.ingestor(download(FILE_A, url=moved)).run(TENANT_A, SEPTEMBER)
    assert again.outcome is Outcome.SAME_VERSION
    assert [m.resource_url for m in await env.manifests()] == [URL]
    assert (await env.run_row(again.run_id)).observed_url == moved


async def test_the_same_bytes_elsewhere_are_independent_versions(env: Env) -> None:
    a = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    other_period = await env.ingestor(download(FILE_A)).run(TENANT_A, AUGUST)
    other_tenant = await env.ingestor(download(FILE_A)).run(TENANT_B, SEPTEMBER)
    for result in (other_period, other_tenant):
        assert (result.outcome, result.version) == (Outcome.STAGED_NEW_VERSION, 1)
        assert result.manifest_id != a.manifest_id


async def test_every_record_is_staged_exactly_as_published(env: Env) -> None:
    published = [
        row(1, amount="-982.10"),
        row(2, amount="358.50"),
        row(3, beneficiary=""),
        row(4, beneficiary="REDACTED"),
        row(5, beneficiary=" Leading Space Ltd "),
        row(6, beneficiary='Comma, Quote "and"\r\nNew line'),
        ["only", "three", "fields"],
        [],
        row(1),  # duplicate-looking
    ]
    result = await env.ingestor(download(csv_bytes(published))).run(TENANT_A, SEPTEMBER)
    assert result.manifest_id is not None
    staged = await env.rows(result.manifest_id)
    assert [list(r.fields) for r in staged] == published
    assert [r.record_number for r in staged] == list(range(1, 10))


async def test_values_that_mean_something_to_sql_or_json_are_kept_verbatim(env: Env) -> None:
    published = [
        ["{a,b}", "NULL", "null", "", "\\", "\\N", "[1]", '{"k": 1}', "\N{GRINNING FACE}", "\t"],
        ["", "", ""],
        [],
    ]
    body = csv_bytes(published, encoding="utf-8")
    result = await env.ingestor(download(body)).run(TENANT_A, SEPTEMBER)
    assert result.manifest_id is not None
    staged = await env.rows(result.manifest_id)
    assert [list(r.fields) for r in staged] == published


async def test_the_manifest_records_its_provenance(env: Env) -> None:
    body = csv_bytes([row(1, beneficiary="O\N{RIGHT SINGLE QUOTATION MARK}Brien")])
    result = await env.ingestor(download(body)).run(TENANT_A, SEPTEMBER)
    [m] = await env.manifests()
    assert (m.source, m.period, m.resource_name, m.resource_url) == (
        "leeds-spending",
        SEPTEMBER,
        "September 2026",
        URL,
    )
    assert (m.sha256, m.byte_size, m.encoding) == (result.sha256, len(body), "windows-1252")
    assert (m.adapter_version, m.licence) == ("leeds/1", "OGL-UK-3.0")
    assert "Open Government Licence" in m.attribution and "ALL transactions" in (
        m.publisher_statement
    )
    assert (m.raw_delete_by - m.staged_at).total_seconds() == 168 * 3600
    assert m.origin_run_id == result.run_id
    assert m.effective_url == URL


async def test_a_redirected_download_records_both_urls_and_is_next_fetched_unconditionally(
    env: Env,
) -> None:
    moved = "https://datamillnorth.org/download/2gpp0/jg3/moved.csv"
    result = await env.ingestor(download(FILE_A, effective=moved)).run(TENANT_A, SEPTEMBER)
    [m] = await env.manifests()
    assert (m.resource_url, m.effective_url) == (URL, moved)
    assert (await env.run_row(result.run_id)).observed_url == moved
    started = await env.store().start(TENANT_A, "leeds-spending", SEPTEMBER, False)
    # The observation is the redirect target's, so the listed URL won't match it.
    assert started.latest is not None and started.latest.url == moved


# --- Conditional requests and runs (R27-M02, M03) ---


async def test_not_modified_points_at_the_observed_version_and_renews_nothing(env: Env) -> None:
    first = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    [before] = await env.manifests()
    source = ScriptedSource([])
    store = env.store()
    started = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, False)
    assert started.latest is not None
    assert (started.latest.url, started.latest.etag) == (URL, '"v1"')
    assert started.latest.manifest_id == first.manifest_id
    source.results.append(NotModified(URL, '"v1"', started.latest.manifest_id))
    await env.sql(
        "UPDATE spa.import_run SET outcome = 'FAILED', reason = 'abandoned', "
        "finished_at = now() WHERE id = :id",
        id=started.run_id,
    )
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    result = await Ingestor(source, store, gate).run(TENANT_A, SEPTEMBER)
    assert (result.outcome, result.manifest_id) == (Outcome.NOT_MODIFIED, first.manifest_id)
    [after] = await env.manifests()
    assert (after.fetched_at, after.raw_delete_by) == (before.fetched_at, before.raw_delete_by)
    run = await env.run_row(result.run_id)
    assert (run.observed_status, run.manifest_id) == (304, first.manifest_id)


async def test_the_observation_offered_is_the_last_successful_one(env: Env) -> None:
    await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    failed = env.ingestor(IngestFailedError(Reason.UNAVAILABLE, URL))
    await failed.run(TENANT_A, SEPTEMBER)
    started = await env.store().start(TENANT_A, "leeds-spending", SEPTEMBER, False)
    assert started.latest is not None and started.latest.etag == '"v1"'


async def test_a_failure_is_recorded_with_its_reason(env: Env) -> None:
    result = await env.ingestor(IngestFailedError(Reason.LICENCE_CHANGED)).run(TENANT_A, SEPTEMBER)
    run = await env.run_row(result.run_id)
    assert (run.outcome, run.reason, run.manifest_id) == ("FAILED", "licence_changed", None)
    assert run.finished_at is not None and await env.manifests() == []


async def test_a_suspended_tenant_starts_nothing(env: Env) -> None:
    with pytest.raises(TenantInactiveError):
        await env.ingestor(download(FILE_A)).run(TENANT_S, SEPTEMBER)
    assert await env.sql("SELECT 1 FROM spa.import_run WHERE tenant_id = :t", t=TENANT_S) == []


async def test_a_tenant_suspended_before_staging_stages_nothing(env: Env) -> None:
    class Suspending(ScriptedSource):
        async def fetch(self, period: Any, conditional: Any) -> Any:
            await env.sql("UPDATE spa.tenant SET status = 'SUSPENDED' WHERE id = :t", t=TENANT_A)
            return await super().fetch(period, conditional)

    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    source = Suspending([download(FILE_A)])
    result = await Ingestor(source, env.store(), gate).run(TENANT_A, SEPTEMBER)
    assert result.reason is Reason.TENANT_INACTIVE and await env.manifests() == []


async def test_a_live_run_is_never_abandoned(env: Env) -> None:
    store = env.store()
    a = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    b = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    assert (await env.run_row(a.run_id)).outcome == "RUNNING"
    staged = await store.stage(_request(a.run_id, FILE_A))
    assert staged.outcome is Outcome.STAGED_NEW_VERSION
    assert (await env.run_row(b.run_id)).outcome == "RUNNING"


async def _expire_run(env: Env, run_id: Any) -> None:
    await env.sql(
        "UPDATE spa.import_run SET started_at = now() - interval '20 minutes', "
        "deadline_at = now() - interval '10 minutes' WHERE id = :id",
        id=run_id,
    )


async def test_an_expired_run_is_abandoned_and_its_late_owner_stages_nothing(env: Env) -> None:
    store = env.store()
    a = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    await _expire_run(env, a.run_id)
    await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    run = await env.run_row(a.run_id)
    assert (run.outcome, run.reason) == ("FAILED", "abandoned")
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)

    class Late(PostgresIngestStore):
        async def start(self, *args: Any) -> Any:
            return a

    result = await Ingestor(ScriptedSource([download(FILE_A)]), Late(env.worker), gate).run(
        TENANT_A, SEPTEMBER
    )
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.ABANDONED)
    assert await env.manifests() == []


async def test_a_run_past_its_deadline_stages_nothing(env: Env) -> None:
    store = env.store()
    a = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    await _expire_run(env, a.run_id)
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)

    class Same(PostgresIngestStore):
        async def start(self, *args: Any) -> Any:
            return a

    result = await Ingestor(ScriptedSource([download(FILE_A)]), Same(env.worker), gate).run(
        TENANT_A, SEPTEMBER
    )
    assert result.reason is Reason.RUN_EXPIRED and await env.manifests() == []


# --- A 304 finishes under the same checks as staging (R28-02) ---


async def _observed_run(env: Env) -> tuple[Any, NotModified]:
    """A staged version, then a new run whose 304 would confirm it."""
    first = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    assert first.manifest_id is not None
    started = await env.store().start(TENANT_A, "leeds-spending", SEPTEMBER, False)
    return started, NotModified(URL, '"v1"', first.manifest_id)


def _resuming(env: Env, started: Any) -> PostgresIngestStore:
    class Resuming(PostgresIngestStore):
        async def start(self, *args: Any) -> Any:
            return started

    return Resuming(env.worker)


async def test_a_tenant_suspended_during_a_conditional_fetch_confirms_nothing(env: Env) -> None:
    started, seen = await _observed_run(env)

    class Suspending(ScriptedSource):
        async def fetch(self, period: Any, conditional: Any) -> Any:
            await env.sql("UPDATE spa.tenant SET status = 'SUSPENDED' WHERE id = :t", t=TENANT_A)
            return await super().fetch(period, conditional)

    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    result = await Ingestor(Suspending([seen]), _resuming(env, started), gate).run(
        TENANT_A, SEPTEMBER
    )
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.TENANT_INACTIVE)
    run = await env.run_row(started.run_id)
    assert (run.outcome, run.reason, run.manifest_id) == ("FAILED", "tenant_inactive", None)


async def test_an_expired_304_confirms_nothing(env: Env) -> None:
    started, seen = await _observed_run(env)
    await _expire_run(env, started.run_id)
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    result = await Ingestor(ScriptedSource([seen]), _resuming(env, started), gate).run(
        TENANT_A, SEPTEMBER
    )
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.RUN_EXPIRED)
    run = await env.run_row(started.run_id)
    assert (run.outcome, run.reason, run.manifest_id) == ("FAILED", "run_expired", None)


async def test_an_expired_304_on_an_abandoned_run_leaves_the_abandonment(env: Env) -> None:
    started, seen = await _observed_run(env)
    await _expire_run(env, started.run_id)
    await env.store().start(TENANT_A, "leeds-spending", SEPTEMBER, True)  # abandons it
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    result = await Ingestor(ScriptedSource([seen]), _resuming(env, started), gate).run(
        TENANT_A, SEPTEMBER
    )
    assert (result.outcome, result.reason) == (Outcome.FAILED, Reason.ABANDONED)
    run = await env.run_row(started.run_id)
    assert (run.reason, run.observed_status) == ("abandoned", None)


class _LostFinish(PostgresIngestStore):
    """Runs a finishing transaction for real, then reports its commit as unknown."""

    def __init__(self, env: Env, committed: bool, started: Any = None) -> None:
        super().__init__(env.worker)
        self._committed = committed
        self._started = started

    async def start(self, *args: Any) -> Any:
        return self._started or await super().start(*args)

    async def _atomic(self, work: Any) -> Any:
        class _RollbackError(Exception):
            pass

        try:
            async with bounded(self._engine) as connection:
                await work(connection)
                if not self._committed:
                    raise _RollbackError
        except _RollbackError:
            pass
        raise CommitUnknownError


@pytest.mark.parametrize("committed", [True, False])
async def test_a_304_whose_commit_is_lost_is_reread(env: Env, committed: bool) -> None:
    started, seen = await _observed_run(env)
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    store = _LostFinish(env, committed, started)
    result = await Ingestor(ScriptedSource([seen]), store, gate).run(TENANT_A, SEPTEMBER)
    run = await env.run_row(started.run_id)
    expected = "NOT_MODIFIED" if committed else "RUNNING"
    assert (result.outcome.value, run.outcome) == (expected, expected)
    assert result.reason is None


# --- Deadlines are checked after the locks (R28-02) ---


async def _deadline_in(env: Env, run_id: Any, milliseconds: int) -> None:
    await env.sql(
        "UPDATE spa.import_run SET deadline_at = clock_timestamp() + "
        "make_interval(secs => :s) WHERE id = :id",
        s=milliseconds / 1000,
        id=run_id,
    )


@pytest.mark.parametrize("finish", ["stage", "not_modified"])
async def test_a_deadline_that_passes_during_the_lock_wait_finishes_nothing(
    env: Env, finish: str
) -> None:
    started, seen = await _observed_run(env)
    store = env.store()
    key = advisory_key(TENANT_A, "leeds-spending", SEPTEMBER)
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
        await _deadline_in(env, started.run_id, 400)
        task: asyncio.Future[Any] = asyncio.ensure_future(
            store.stage(_request(started.run_id, FILE_B))
            if finish == "stage"
            else store.not_modified(TENANT_A, started.run_id, SPEC.source, SEPTEMBER, seen)
        )
        await env.a_lock_waiter()  # it began before the deadline and now waits
        await asyncio.sleep(0.6)  # the deadline passes; well inside the 2 s lock timeout
    with pytest.raises(RunExpiredError):
        await task
    assert (await env.run_row(started.run_id)).outcome == "RUNNING"  # rolled back
    assert len(await env.manifests()) == 1  # FILE_B was never staged


async def test_a_run_of_another_period_can_t_be_finished(env: Env) -> None:
    started, seen = await _observed_run(env)
    with pytest.raises(Exception):  # noqa: B017 - refused, whatever the class
        await env.store().not_modified(TENANT_A, started.run_id, SPEC.source, AUGUST, seen)
    assert (await env.run_row(started.run_id)).outcome == "RUNNING"


async def test_a_failure_never_overwrites_a_success(env: Env) -> None:
    result = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    assert result.run_id is not None
    recorded = await env.store().fail(TENANT_A, result.run_id, Reason.DATABASE_ERROR, None, None)
    assert recorded is False
    assert (await env.run_row(result.run_id)).outcome == "STAGED_NEW_VERSION"


def _request(run_id: Any, body: bytes) -> StageRequest:
    fetched = download(body)
    return StageRequest(
        TENANT_A,
        run_id,
        SPEC,
        SEPTEMBER,
        fetched.resource_name,
        fetched.url,
        fetched.effective_url,
        fetched.etag,
        None,
        fetched.sha256,
        len(body),
        fetched.fetched_at,
        parse(body, HEADER),
    )


# --- Concurrency (R27-M03) ---


async def test_two_runs_of_the_same_bytes_at_once_make_one_version(env: Env) -> None:
    results = await asyncio.gather(
        env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER),
        env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER),
    )
    assert sorted(r.outcome for r in results) == [Outcome.SAME_VERSION, Outcome.STAGED_NEW_VERSION]
    assert len(await env.manifests()) == 1


async def test_two_runs_of_different_bytes_at_once_make_two_versions(env: Env) -> None:
    results = await asyncio.gather(
        env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER),
        env.ingestor(download(FILE_B)).run(TENANT_A, SEPTEMBER),
    )
    assert all(r.outcome is Outcome.STAGED_NEW_VERSION for r in results)
    assert sorted(m.version for m in await env.manifests()) == [1, 2]


async def test_staging_waits_for_a_holder_of_the_period_lock(env: Env) -> None:
    store = env.store()
    started = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    key = advisory_key(TENANT_A, "leeds-spending", SEPTEMBER)
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": key})
        with pytest.raises(Exception) as caught:  # the 2 s lock timeout, then rollback
            await store.stage(_request(started.run_id, FILE_A))
        assert not isinstance(caught.value, CommitUnknownError)
    assert await env.manifests() == []


def test_the_advisory_key_is_stable_and_length_prefixed() -> None:
    key = advisory_key(TENANT_A, "leeds-spending", SEPTEMBER)
    assert key == advisory_key(TENANT_A, "leeds-spending", SEPTEMBER)
    assert key != advisory_key(TENANT_A, "leeds-spending", AUGUST)
    assert -(2**63) <= key < 2**63


# --- Atomicity and unknown commits (R27-M03) ---


async def _fail_audit(env: Env, action: str) -> None:
    await env.sql(
        "CREATE OR REPLACE FUNCTION public.it_fail_audit() RETURNS trigger LANGUAGE plpgsql "
        "AS $$ BEGIN IF NEW.action = TG_ARGV[0] THEN RAISE EXCEPTION 'it'; END IF; "
        "RETURN NEW; END $$"
    )
    await env.sql(
        "CREATE TRIGGER it_fail_audit BEFORE INSERT ON spa.audit_event FOR EACH ROW "
        f"EXECUTE FUNCTION public.it_fail_audit('{action}')"
    )


async def test_an_audit_failure_rolls_back_the_whole_version(env: Env) -> None:
    await _fail_audit(env, "source.version_staged")
    result = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    assert result.reason is Reason.DATABASE_ERROR
    assert await env.manifests() == []
    assert await env.sql("SELECT 1 FROM spa.raw_row WHERE tenant_id = :t", t=TENANT_A) == []
    assert (await env.run_row(result.run_id)).outcome == "FAILED"


class _LostCommit(PostgresIngestStore):
    """Stages for real, then reports the commit outcome as unknown."""

    def __init__(self, env: Env, committed: bool) -> None:
        super().__init__(env.worker)
        self._committed = committed

    async def stage(self, request: StageRequest) -> Staged:
        class _RollbackError(Exception):
            pass

        try:
            async with bounded(self._engine) as connection:
                await self._stage(connection, request)
                if not self._committed:
                    raise _RollbackError
        except _RollbackError:
            pass
        raise CommitUnknownError


@pytest.mark.parametrize("committed", [True, False])
async def test_an_unknown_commit_is_reread_never_recorded_as_failed(
    env: Env, committed: bool
) -> None:
    gate = Gate(LocalOpenWindow(), RunMode.NORMAL)
    source = ScriptedSource([download(FILE_A)])
    result = await Ingestor(source, _LostCommit(env, committed), gate).run(TENANT_A, SEPTEMBER)
    run = await env.run_row(result.run_id)
    if committed:
        assert result.outcome is Outcome.STAGED_NEW_VERSION
        assert run.outcome == "STAGED_NEW_VERSION" and len(await env.manifests()) == 1
    else:
        assert result.outcome is Outcome.RUNNING and run.outcome == "RUNNING"
        assert await env.manifests() == []


async def test_a_full_month_stages_well_within_the_deadline(env: Env) -> None:
    body = month(20_000)  # about a Leeds month
    began = time.perf_counter()
    result = await env.ingestor(download(body)).run(TENANT_A, SEPTEMBER)
    assert result.outcome is Outcome.STAGED_NEW_VERSION and result.rows == 20_000
    assert result.staging_seconds is not None and result.staging_seconds < 10
    assert time.perf_counter() - began < 30


async def test_logs_never_carry_field_values(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    await _fail_audit(env, "source.version_staged")
    await env.ingestor(download(FILE_B)).run(TENANT_A, SEPTEMBER)
    assert "ingest.finished" in caplog.text and MARKER not in caplog.text


# --- The database contract (R27-M04) ---


@asynccontextmanager
async def _as_worker(env: Env, tenant: Any = TENANT_A) -> Any:
    async with (
        connect(env.cluster, "spa_worker", database=DATABASE) as connection,
        connection.begin(),
    ):
        await context.apply(connection, context.TenantContext(tenant, context.AuthMode.SERVICE))
        yield connection


async def _staged(env: Env) -> Any:
    await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    [manifest] = await env.manifests()
    return manifest


def _as_worker_sql(env: Env, statement: str, **params: Any) -> Callable[[], Awaitable[None]]:
    async def attempt() -> None:
        async with _as_worker(env) as connection:
            await connection.execute(text(statement), params)

    return attempt


@pytest.mark.parametrize(
    "column",
    ["sha256", "resource_url", "licence", "version", "staged_at", "raw_delete_by", "period"],
)
async def test_provenance_columns_can_t_be_changed(env: Env, column: str) -> None:
    manifest = await _staged(env)
    value = {"version": "7", "period": "'2026-08-01'"}.get(column, f"{column}")
    statement = f"UPDATE spa.source_manifest SET {column} = {value} WHERE id = :id"
    await expect_error(_as_worker_sql(env, statement, id=manifest.id), DENIED)


async def test_the_worker_can_t_choose_its_staging_time(env: Env) -> None:
    manifest = await _staged(env)
    statement = (
        "INSERT INTO spa.import_run (id, tenant_id, source, period, force_fetch, deadline_at, "
        "started_at) VALUES (:id, :t, 'leeds-spending', '2026-09-01', true, now(), now())"
    )
    await expect_error(_as_worker_sql(env, statement, id=uuid4(), t=TENANT_A), DENIED)
    assert manifest is not None


async def test_a_finished_run_can_t_be_changed(env: Env) -> None:
    result = await env.ingestor(download(FILE_A)).run(TENANT_A, SEPTEMBER)
    statement = "UPDATE spa.import_run SET observed_url = 'x' WHERE id = :id"
    await expect_error(_as_worker_sql(env, statement, id=result.run_id), RAISED)


async def test_a_deleted_staging_never_comes_back(env: Env) -> None:
    manifest = await _staged(env)
    await env.sql("DELETE FROM spa.raw_row WHERE manifest_id = :id", id=manifest.id)
    await env.sql(
        "UPDATE spa.source_manifest SET status = 'RAW_DELETED', raw_deleted_at = now(), "
        "raw_disposition = 'EXPIRED_UNVERIFIED', raw_deleted_rows = 5, "
        "staged_at = staged_at - interval '169 hours', "
        "raw_delete_by = raw_delete_by - interval '169 hours' WHERE id = :id",
        id=manifest.id,
    )
    statement = (
        "UPDATE spa.source_manifest SET status = 'STAGED', raw_disposition = NULL, "
        "raw_deleted_at = NULL, raw_deleted_rows = NULL WHERE id = :id"
    )
    await expect_error(_as_worker_sql(env, statement, id=manifest.id), RAISED)


@pytest.mark.parametrize(
    ("statement", "code"),
    [
        # Verification evidence on a version that isn't verified.
        (
            "UPDATE spa.source_manifest SET verified_at = now(), "
            "rows_normalized = rows_staged, rows_rejected = 0 WHERE id = :id",
            CHECK,
        ),
        # Verified without counts.
        (
            "UPDATE spa.source_manifest SET status = 'VERIFIED', verified_at = now(), "
            "normalizer_version = 'leeds-normalizer/1' WHERE id = :id",
            CHECK,
        ),
        # Counts that don't reconcile to the rows staged.
        (
            "UPDATE spa.source_manifest SET status = 'VERIFIED', verified_at = now(), "
            "normalizer_version = 'leeds-normalizer/1', rows_normalized = 1, rows_rejected = 1 "
            "WHERE id = :id",
            CHECK,
        ),
        # Verified at or after the deadline.
        (
            "UPDATE spa.source_manifest SET status = 'VERIFIED', verified_at = raw_delete_by, "
            "normalizer_version = 'leeds-normalizer/1', rows_normalized = rows_staged, "
            "rows_rejected = 0 WHERE id = :id",
            CHECK,
        ),
        # Verified without the normalizer that did it (SPA-07).
        (
            "UPDATE spa.source_manifest SET status = 'VERIFIED', verified_at = now(), "
            "rows_normalized = rows_staged, rows_rejected = 0 WHERE id = :id",
            CHECK,
        ),
        # A deadline other than exactly 168 hours.
        (
            "UPDATE spa.source_manifest SET staged_at = staged_at + interval '1 hour' "
            "WHERE id = :id",
            CHECK,
        ),
        # Verified without a time.
        ("UPDATE spa.source_manifest SET status = 'VERIFIED' WHERE id = :id", CHECK),
        # A run pointing at another period's manifest.
        (
            "UPDATE spa.import_run SET manifest_id = :id, period = '2026-08-01' "
            "WHERE manifest_id = :id",
            FK,
        ),
    ],
)
async def test_the_schema_refuses_inconsistent_states(env: Env, statement: str, code: str) -> None:
    manifest = await _staged(env)
    # Constraints only: the guards (which would refuse first) are tested on their own.
    await env.sql("ALTER TABLE spa.import_run DISABLE TRIGGER import_run_finished")
    await env.sql("ALTER TABLE spa.source_manifest DISABLE TRIGGER source_manifest_forward")
    try:
        await expect_error(lambda: env.sql(statement, id=manifest.id), code)
    finally:
        await env.sql("ALTER TABLE spa.import_run ENABLE TRIGGER import_run_finished")
        await env.sql("ALTER TABLE spa.source_manifest ENABLE TRIGGER source_manifest_forward")


@pytest.mark.parametrize(
    ("changes", "code"),
    [
        # A deletion count that isn't the rows staged.
        (
            "raw_disposition = 'EXPIRED_UNVERIFIED', raw_deleted_at = clock_timestamp(), "
            "raw_deleted_rows = 4",
            CHECK,
        ),
        # An expired deletion dated before the deadline.
        (
            "raw_disposition = 'EXPIRED_UNVERIFIED', raw_deleted_at = staged_at, "
            "raw_deleted_rows = rows_staged",
            CHECK,
        ),
        # A deleted state without its disposition.
        ("raw_deleted_at = clock_timestamp(), raw_deleted_rows = rows_staged", CHECK),
    ],
)
async def test_a_deletion_record_must_be_accurate(env: Env, changes: str, code: str) -> None:
    manifest = await _staged(env)
    await env.expire(manifest.id)
    await env.sql("DELETE FROM spa.raw_row WHERE manifest_id = :id", id=manifest.id)
    statement = f"UPDATE spa.source_manifest SET status = 'RAW_DELETED', {changes} WHERE id = :id"
    await expect_error(lambda: env.sql(statement, id=manifest.id), code)


# The lifecycle as the worker sees it, with its real grants (R28-03).

_VERIFY = (
    "UPDATE spa.source_manifest SET status = 'VERIFIED', verified_at = clock_timestamp(), "
    "rows_normalized = rows_staged, rows_rejected = 0, "
    "normalizer_version = 'leeds-normalizer/1' WHERE id = :id"
)


async def test_the_worker_can_verify_a_version_within_its_deadline(env: Env) -> None:
    # Only through normalization now: a bare status change has no outcomes to prove.
    manifest = await _staged(env)
    await expect_error(_as_worker_sql(env, _VERIFY, id=manifest.id), RAISED)
    assert (await env.normalizer().run(TENANT_A, manifest.id)).ok
    [after] = await env.manifests()
    assert (after.status, after.rows_normalized, after.rows_rejected) == ("VERIFIED", 5, 0)


async def test_an_expired_version_can_t_be_verified(env: Env) -> None:
    manifest = await _staged(env)
    await env.expire(manifest.id)
    statement = (
        "UPDATE spa.source_manifest SET status = 'VERIFIED', "
        "verified_at = staged_at + interval '1 hour', rows_normalized = rows_staged, "
        "rows_rejected = 0 WHERE id = :id"
    )
    await expect_error(_as_worker_sql(env, statement, id=manifest.id), RAISED)


async def test_verification_evidence_is_final(env: Env) -> None:
    manifest = await _staged(env)
    assert (await env.normalizer().run(TENANT_A, manifest.id)).ok
    statement = (
        "UPDATE spa.source_manifest SET rows_normalized = 4, rows_rejected = 1 WHERE id = :id"
    )
    await expect_error(_as_worker_sql(env, statement, id=manifest.id), RAISED)


@pytest.mark.parametrize(
    ("prepare", "disposition"),
    [
        # Rows still there.
        ("SELECT 1", "EXPIRED_UNVERIFIED"),
        # Rows gone, but a verified disposition for a version never verified.
        ("DELETE FROM spa.raw_row WHERE manifest_id = :id", "VERIFIED_DELETED"),
    ],
)
async def test_a_version_is_marked_deleted_only_when_it_is(
    env: Env, prepare: str, disposition: str
) -> None:
    manifest = await _staged(env)
    await env.expire(manifest.id)
    await env.as_worker(prepare, id=manifest.id)
    evidence = (
        "verified_at = staged_at, rows_normalized = rows_staged, rows_rejected = 0, "
        if disposition == "VERIFIED_DELETED"
        else ""
    )
    statement = (
        f"UPDATE spa.source_manifest SET {evidence}status = 'RAW_DELETED', "
        f"raw_disposition = '{disposition}', raw_deleted_at = clock_timestamp(), "
        "raw_deleted_rows = rows_staged WHERE id = :id"
    )
    await expect_error(_as_worker_sql(env, statement, id=manifest.id), RAISED)


_ADD_ROW = (
    "INSERT INTO spa.raw_row (tenant_id, manifest_id, record_number, line_number, fields) "
    "VALUES (:t, :id, 99, 100, ARRAY['x'])"
)


async def test_a_finished_version_gains_no_rows(env: Env) -> None:
    manifest = await _staged(env)  # its run has finished
    await expect_error(_as_worker_sql(env, _ADD_ROW, t=TENANT_A, id=manifest.id), RAISED)


async def test_an_expired_or_deleted_version_gains_no_rows(env: Env) -> None:
    manifest = await _staged(env)
    await env.expire(manifest.id)
    await expect_error(_as_worker_sql(env, _ADD_ROW, t=TENANT_A, id=manifest.id), RAISED)
    await env.sql("DELETE FROM spa.raw_row WHERE manifest_id = :id", id=manifest.id)
    await env.sql(
        "UPDATE spa.source_manifest SET status = 'RAW_DELETED', "
        "raw_disposition = 'EXPIRED_UNVERIFIED', raw_deleted_at = clock_timestamp(), "
        "raw_deleted_rows = rows_staged WHERE id = :id",
        id=manifest.id,
    )
    await expect_error(_as_worker_sql(env, _ADD_ROW, t=TENANT_A, id=manifest.id), RAISED)


async def test_raw_fields_must_be_a_flat_array(env: Env) -> None:
    manifest = await _staged(env)
    statement = _ADD_ROW.replace("ARRAY['x']", "ARRAY[ARRAY['x'], ARRAY['y']]")
    await expect_error(_as_worker_sql(env, statement, t=TENANT_A, id=manifest.id), CHECK)


def _parsed_with(value: str) -> Parsed:
    parsed = parse(FILE_A, HEADER)
    return Parsed(
        parsed.encoding,
        parsed.header_fingerprint,
        parsed.raw_header_fingerprint,
        [Record(1, 2, (value,))],
    )


async def test_the_database_bounds_a_raw_field_even_past_the_parser(env: Env) -> None:
    store = env.store()
    started = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    request = _request(started.run_id, FILE_A)
    longest = dataclasses.replace(request, parsed=_parsed_with("x" * 2000))
    with pytest.raises(Exception):  # noqa: B017 - the database's refusal
        await store.stage(dataclasses.replace(request, parsed=_parsed_with("x" * 2001)))
    assert await env.manifests() == []
    staged = await store.stage(longest)
    assert staged.outcome is Outcome.STAGED_NEW_VERSION


async def test_a_period_must_be_the_first_of_a_month(env: Env) -> None:
    statement = (
        "INSERT INTO spa.import_run (id, tenant_id, source, period, force_fetch, deadline_at) "
        "VALUES (:id, :t, 'leeds-spending', '2026-09-02', true, now() + interval '1 minute')"
    )
    await expect_error(_as_worker_sql(env, statement, id=uuid4(), t=TENANT_A), CHECK)


async def test_another_tenant_s_staging_is_invisible(env: Env) -> None:
    await _staged(env)
    async with _as_worker(env, TENANT_B) as connection:
        for table in ("import_run", "source_manifest", "raw_row"):
            found = await connection.execute(text(f"SELECT 1 FROM spa.{table}"))
            assert found.all() == [], table
