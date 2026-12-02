"""Normalization against real PostgreSQL, as the real worker and app logins (SPA-07, R31)."""

import asyncio
import logging
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.adapters.councils.leeds import HEADER, SPEC
from spa.adapters.councils.leeds_mapping import LeedsMapping
from spa.app.ingest import CommitUnknownError, Outcome, Record, StageRequest, parse
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode, WindowState
from spa.app.normalize import (
    Normalizer,
    Outcomes,
    Recorded,
    Verified,
    Version,
    VersionExpiredError,
    _Classifier,
)
from spa.app.normalize import Outcome as Normalized
from spa.app.staging import StagingPruner
from spa.db import context
from spa.db.ingest import PostgresIngestStore
from spa.db.normalize import PostgresNormalizeStore
from spa.jobs import after_ingest
from tests.ingest_fixtures import MARKER, csv_bytes, row
from tests.integration.db.ingest_env import (
    AUGUST,
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, expect_error, require_database, sqlstate

require_database()
pytestmark = pytest.mark.integration

DENIED = "42501"
CHECK = "23514"
FK = "23503"
RAISED = "P0001"
GATE = Gate(LocalOpenWindow(), RunMode.NORMAL)


def _mixed() -> list[list[str]]:
    """Every kind of record the mapping must keep or reject, in one month."""
    rows = [
        row(1, amount="1250.00"),
        row(2, amount="-982.40"),  # a credit
        row(3, amount="0"),  # zero
        row(4, amount="358.50"),  # below 500
        row(5, amount="1.005"),  # extra precision, half-even -> 1.00
        row(6, beneficiary=""),  # blank: still a payment
        row(7, beneficiary="REDACTED"),  # pinned marker
        row(8, amount="1250.00"),  # duplicate-looking of 1
        row(9, amount="12,00"),  # rejected: format
        row(10, amount=""),  # rejected: missing
        row(11, card="Maybe"),  # rejected: card value
        ["only", "three", "fields"],  # rejected: width
        [""] * 15,  # rejected: empty
    ]
    rows[7][9] = rows[0][9]  # the same transaction number as record 1
    rows[1][8] = "31/08/2026"  # a payment date outside the file's month
    return rows


async def _stage(
    env: Env,
    rows: Sequence[Sequence[str]],
    tenant: UUID = TENANT_A,
    period: date = SEPTEMBER,
) -> UUID:
    result = await env.ingestor(download(csv_bytes(rows))).run(tenant, period)
    assert result.outcome is Outcome.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    return result.manifest_id


def _request(run_id: UUID, body: bytes) -> StageRequest:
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


async def _payments(env: Env, manifest_id: UUID) -> list[Any]:
    return await env.sql(
        "SELECT * FROM spa.payment WHERE manifest_id = :m ORDER BY record_number", m=manifest_id
    )


async def _rejections(env: Env, manifest_id: UUID) -> list[Any]:
    return await env.sql(
        "SELECT * FROM spa.payment_rejection WHERE manifest_id = :m ORDER BY record_number",
        m=manifest_id,
    )


async def _manifest(env: Env, manifest_id: UUID) -> Any:
    [manifest] = await env.sql("SELECT * FROM spa.source_manifest WHERE id = :m", m=manifest_id)
    return manifest


@asynccontextmanager
async def _worker(env: Env, tenant: UUID = TENANT_A) -> AsyncIterator[AsyncConnection]:
    async with connect(env.cluster, "spa_worker", database=DATABASE) as connection:
        await connection.begin()
        await context.apply(connection, context.TenantContext(tenant, context.AuthMode.SERVICE))
        yield connection
        await connection.commit()


# --- The whole path ---


async def test_a_month_becomes_payments_and_rejections_exactly_once(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    result = await env.normalizer().run(TENANT_A, manifest_id)
    assert (result.outcome, result.rows_normalized, result.rows_rejected) == (
        Normalized.NORMALIZED,
        8,
        5,
    )
    assert result.rejections == {
        "EMPTY_RECORD": 1,
        "INVALID_FORMAT:amount": 1,
        "INVALID_VALUE:card_payment": 1,
        "MISSING_VALUE:amount": 1,
        "WRONG_FIELD_COUNT": 1,
    }
    manifest = await _manifest(env, manifest_id)
    assert (manifest.status, manifest.rows_normalized, manifest.rows_rejected) == (
        "VERIFIED",
        8,
        5,
    )
    assert manifest.normalizer_version == "leeds-normalizer/1"
    assert [a.action for a in await env.audits(manifest_id)] == [
        "source.version_staged",
        "source.normalized",
    ]
    staged = {r.record_number: r.line_number for r in await env.rows(manifest_id)}
    outcomes = {p.record_number: p.line_number for p in await _payments(env, manifest_id)}
    outcomes |= {j.record_number: j.line_number for j in await _rejections(env, manifest_id)}
    assert outcomes == staged  # one outcome per staged record, by record and line


async def test_payments_keep_the_published_values(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.normalizer().run(TENANT_A, manifest_id)
    by_record = {p.record_number: p for p in await _payments(env, manifest_id)}
    first = by_record[1]
    assert (first.supplier_status, first.supplier_name, first.amount) == (
        "NAMED",
        MARKER,
        Decimal("1250.00"),
    )
    assert (first.amount_basis, first.payment_date, first.card_payment) == (
        "as_published",
        date(2026, 9, 2),
        False,
    )
    assert first.expense_type == "Third Party Payments?"  # kept as published
    assert (first.source, first.period) == ("leeds-spending", SEPTEMBER)
    assert by_record[2].amount == Decimal("-982.40")
    assert by_record[2].payment_date == date(2026, 8, 31)  # kept, not refused
    assert by_record[3].amount == Decimal("0.00")
    assert by_record[5].amount == Decimal("1.00")
    assert (by_record[6].supplier_status, by_record[6].supplier_name) == ("BLANK", None)
    assert (by_record[7].supplier_status, by_record[7].supplier_name) == ("REDACTED", None)
    assert by_record[8].reference == by_record[1].reference  # both kept


async def test_rejections_carry_codes_and_provenance_not_content(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.normalizer().run(TENANT_A, manifest_id)
    rejections = await _rejections(env, manifest_id)
    assert [(r.record_number, r.code, r.field) for r in rejections] == [
        (9, "INVALID_FORMAT", "amount"),
        (10, "MISSING_VALUE", "amount"),
        (11, "INVALID_VALUE", "card_payment"),
        (12, "WRONG_FIELD_COUNT", None),
        (13, "EMPTY_RECORD", None),
    ]
    assert len({r.source_fingerprint for r in rejections}) == 5
    assert set(rejections[0]._fields) == {
        "tenant_id",
        "manifest_id",
        "record_number",
        "line_number",
        "code",
        "field",
        "source_fingerprint",
    }


async def test_an_empty_version_is_normalized_with_no_outcomes(env: Env) -> None:
    manifest_id = await _stage(env, [])
    result = await env.normalizer().run(TENANT_A, manifest_id)
    assert (result.outcome, result.rows_normalized, result.rows_rejected) == (
        Normalized.NORMALIZED,
        0,
        0,
    )
    assert (await _manifest(env, manifest_id)).status == "VERIFIED"


async def test_normalizing_again_is_a_no_op_before_and_after_the_prune(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    normalizer = env.normalizer()
    assert (await normalizer.run(TENANT_A, manifest_id)).outcome is Normalized.NORMALIZED
    again = await normalizer.run(TENANT_A, manifest_id)
    assert (again.outcome, again.rows_normalized, again.rows_rejected) == (
        Normalized.ALREADY_NORMALIZED,
        8,
        5,
    )
    assert (await StagingPruner(env.staging(), GATE).run()).verified == 1
    pruned = await _manifest(env, manifest_id)
    assert (pruned.status, pruned.raw_disposition) == ("RAW_DELETED", "VERIFIED_DELETED")
    assert (await normalizer.run(TENANT_A, manifest_id)).outcome is Normalized.ALREADY_NORMALIZED
    assert len(await _payments(env, manifest_id)) == 8  # outcomes outlive the raw rows
    assert len(await env.audits(manifest_id)) == 3  # staged, normalized, deleted: no more


async def test_reimporting_the_same_bytes_normalizes_nothing_again(env: Env) -> None:
    body = csv_bytes(_mixed())
    first = await env.ingestor(download(body)).run(TENANT_A, SEPTEMBER)
    assert await after_ingest(env.normalizer(), TENANT_A, first) == 0
    again = await env.ingestor(download(body)).run(TENANT_A, SEPTEMBER)
    assert again.outcome is Outcome.SAME_VERSION
    assert await after_ingest(env.normalizer(), TENANT_A, again) == 0
    assert len(await env.sql("SELECT 1 FROM spa.payment")) == 8


async def test_a_matched_version_still_waiting_is_reported_not_normalized(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    body = csv_bytes(_mixed())
    await env.ingestor(download(body)).run(TENANT_A, SEPTEMBER)  # staged, never normalized
    again = await env.ingestor(download(body)).run(TENANT_A, SEPTEMBER)
    with caplog.at_level(logging.WARNING):
        assert await after_ingest(env.normalizer(), TENANT_A, again) == 1
    assert "normalize.pending" in caplog.text and "spa.jobs normalize" in caplog.text
    assert await env.sql("SELECT 1 FROM spa.payment") == []


# --- Refusals that leave nothing behind ---


async def test_an_audit_failure_rolls_everything_back(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.sql(
        "CREATE OR REPLACE FUNCTION public.it_fail_audit() RETURNS trigger LANGUAGE plpgsql "
        "AS $$ BEGIN IF NEW.action = 'source.normalized' THEN RAISE EXCEPTION 'no'; END IF; "
        "RETURN NEW; END $$"
    )
    await env.sql(
        "CREATE TRIGGER it_fail_audit BEFORE INSERT ON spa.audit_event "
        "FOR EACH ROW EXECUTE FUNCTION public.it_fail_audit()"
    )
    result = await env.normalizer().run(TENANT_A, manifest_id)
    assert result.outcome is Normalized.FAILED
    assert (await _manifest(env, manifest_id)).status == "STAGED"
    assert await _payments(env, manifest_id) == []
    assert await _rejections(env, manifest_id) == []
    assert await env.sql("SELECT 1 FROM spa.normalized_version") == []


async def test_an_expired_version_is_refused(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.expire(manifest_id)
    assert (await env.normalizer().run(TENANT_A, manifest_id)).outcome is Normalized.EXPIRED
    assert await _payments(env, manifest_id) == []


async def test_a_version_deleted_unverified_is_never_normalized(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.expire(manifest_id)
    assert (await StagingPruner(env.staging(), GATE).run()).expired == 1
    result = await env.normalizer().run(TENANT_A, manifest_id)
    assert result.outcome is Normalized.DELETED_UNVERIFIED


async def test_another_tenants_version_isn_t_found(env: Env) -> None:
    manifest_id = await _stage(env, _mixed(), tenant=TENANT_B)
    result = await env.normalizer().run(TENANT_A, manifest_id)
    assert result.outcome is Normalized.NOT_FOUND
    assert (await env.normalizer().run(TENANT_A, uuid4())).outcome is Normalized.NOT_FOUND


@pytest.mark.parametrize(
    "damage",
    [
        "DELETE FROM spa.raw_row WHERE manifest_id = :m AND record_number = 3",
        # The same count, the wrong ordinals.
        "UPDATE spa.raw_row SET record_number = 14, line_number = 99 "
        "WHERE manifest_id = :m AND record_number = 13",
    ],
)
async def test_incomplete_staging_is_refused(env: Env, damage: str) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.sql(damage, m=manifest_id)
    result = await env.normalizer().run(TENANT_A, manifest_id)
    assert result.outcome is Normalized.INCOMPLETE_STAGING
    assert await _payments(env, manifest_id) == []


async def test_an_unreviewed_redaction_like_name_stops_the_version(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    rows = _mixed()
    rows[0][13] = "Redacted Personal Data"
    manifest_id = await _stage(env, rows)
    with caplog.at_level(logging.INFO):
        result = await env.normalizer().run(TENANT_A, manifest_id)
    assert result.outcome is Normalized.MAPPING_REVIEW_REQUIRED
    assert (await _manifest(env, manifest_id)).status == "STAGED"
    assert await _payments(env, manifest_id) == []
    assert "Personal Data" not in caplog.text and "count=1" in caplog.text


async def test_a_suspended_tenant_normalizes_nothing(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.sql("UPDATE spa.tenant SET status = 'SUSPENDED' WHERE id = :t", t=TENANT_A)
    result = await env.normalizer().run(TENANT_A, manifest_id)
    assert result.outcome is Normalized.TENANT_INACTIVE
    assert await _payments(env, manifest_id) == []


class _Closing:
    """A window that closes once the locks are held."""

    def __init__(self) -> None:
        self.calls = 0

    async def current(self) -> WindowState:
        self.calls += 1
        return WindowState.OPEN if self.calls == 1 else WindowState.CLOSED


async def test_a_window_that_closes_under_the_locks_writes_nothing(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    mapping = LeedsMapping(frozenset({"REDACTED"}))
    gate = Gate(_Closing(), RunMode.NORMAL)
    normalizer = Normalizer(PostgresNormalizeStore(env.worker), gate, {mapping.source: mapping})
    assert (await normalizer.run(TENANT_A, manifest_id)).outcome is Normalized.WINDOW_CLOSED
    assert await _payments(env, manifest_id) == []


# --- Deadlines, by the database clock, under the locks ---


async def _deadline_in(env: Env, manifest_id: UUID, milliseconds: int) -> None:
    # One clock reading for both columns: the deadline stays exactly 168 hours on.
    await env.sql(
        "WITH d AS (SELECT clock_timestamp() + make_interval(secs => :s) AS at) "
        "UPDATE spa.source_manifest SET raw_delete_by = d.at, "
        "staged_at = d.at - interval '168 hours' FROM d WHERE id = :m",
        s=milliseconds / 1000,
        m=manifest_id,
    )


async def test_a_deadline_that_passes_during_the_lock_wait_normalizes_nothing(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    await _deadline_in(env, manifest_id, 500)  # before the row is held: one writer at a time
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        await holder.execute(
            text("SELECT 1 FROM spa.source_manifest WHERE id = :m FOR UPDATE"), {"m": manifest_id}
        )
        task: asyncio.Future[Any] = asyncio.ensure_future(
            env.normalizer().run(TENANT_A, manifest_id)
        )
        await env.a_lock_waiter()
        await asyncio.sleep(0.6)  # the deadline passes; inside the 2 s lock timeout
    assert (await task).outcome is Normalized.EXPIRED
    assert await _payments(env, manifest_id) == []


class _Slow(_Classifier):
    """Classifies normally, after a pause at a chosen step."""

    def __init__(self, env: Env, pause: float, where: str) -> None:
        mapping = LeedsMapping(frozenset({"REDACTED"}))
        super().__init__(GATE, {mapping.source: mapping})
        self._pause = pause
        self._where = where

    async def prepare(self, version: Version, records: Sequence[Record]) -> str:
        if self._where == "prepare":
            await asyncio.sleep(self._pause)
        return await super().prepare(version, records)

    async def classify(self, version: Version, records: Sequence[Record]) -> Outcomes:
        outcomes = await super().classify(version, records)
        if self._where == "classify":
            await asyncio.sleep(self._pause)
        return outcomes


@pytest.mark.parametrize("where", ["prepare", "classify"])
async def test_a_deadline_that_passes_while_classifying_normalizes_nothing(
    env: Env, where: str
) -> None:
    manifest_id = await _stage(env, _mixed())
    await _deadline_in(env, manifest_id, 300)
    with pytest.raises(VersionExpiredError):
        await PostgresNormalizeStore(env.worker).normalize(
            TENANT_A, manifest_id, _Slow(env, 0.5, where)
        )
    assert (await _manifest(env, manifest_id)).status == "STAGED"
    assert await _payments(env, manifest_id) == []


# --- Concurrency ---


async def test_two_normalizations_at_once_give_one_result(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())
    first, second = await asyncio.gather(
        env.normalizer().run(TENANT_A, manifest_id), env.normalizer().run(TENANT_A, manifest_id)
    )
    assert {first.outcome, second.outcome} == {
        Normalized.NORMALIZED,
        Normalized.ALREADY_NORMALIZED,
    }
    assert len(await _payments(env, manifest_id)) == 8
    assert len(await env.audits(manifest_id)) == 2


async def test_a_prune_due_during_normalization_waits_and_never_deletes_under_it(
    env: Env,
) -> None:
    # The deadline passes while normalization holds the manifest. The pruner, now seeing
    # it due, waits for the parent lock; normalization refuses at its next clock check
    # and rolls back; only then are the rows deleted, as expired.
    manifest_id = await _stage(env, _mixed())
    await _deadline_in(env, manifest_id, 600)
    store = PostgresNormalizeStore(env.worker)
    task = asyncio.ensure_future(store.normalize(TENANT_A, manifest_id, _Slow(env, 1.2, "prepare")))
    await asyncio.sleep(0.8)  # due now, and still held
    pruned = await StagingPruner(env.staging(), GATE).run()
    with pytest.raises(VersionExpiredError):
        await task
    assert (pruned.expired, pruned.failed) == (1, 0)
    after = await _manifest(env, manifest_id)
    assert (after.status, after.raw_disposition) == ("RAW_DELETED", "EXPIRED_UNVERIFIED")
    assert await _payments(env, manifest_id) == []


# --- A lost commit outcome is re-read under the locks ---


class _LostCommit(PostgresNormalizeStore):
    def __init__(self, env: Env, committed: bool, prune: bool = False) -> None:
        super().__init__(env.worker)
        self._env = env
        self._committed = committed
        self._prune = prune

    async def normalize(self, tenant_id: UUID, manifest_id: UUID, classifier: Any) -> Verified:
        if self._committed:
            await super().normalize(tenant_id, manifest_id, classifier)
            if self._prune:
                await StagingPruner(self._env.staging(), GATE).run()
        raise CommitUnknownError


@pytest.mark.parametrize(
    ("committed", "prune", "expected"),
    [
        (True, False, Normalized.NORMALIZED),
        (True, True, Normalized.NORMALIZED),  # pruned before the re-read: still verified
        (False, False, Normalized.FAILED),  # not committed: retry while in time
    ],
)
async def test_a_lost_commit_is_reread(
    env: Env, committed: bool, prune: bool, expected: Normalized
) -> None:
    manifest_id = await _stage(env, _mixed())
    mapping = LeedsMapping(frozenset({"REDACTED"}))
    normalizer = Normalizer(_LostCommit(env, committed, prune), GATE, {mapping.source: mapping})
    result = await normalizer.run(TENANT_A, manifest_id)
    assert result.outcome is expected
    if committed:
        assert (result.rows_normalized, result.rows_rejected) == (8, 5)
    assert len(await env.audits(manifest_id)) == (1 if not committed else 2 + prune)


async def test_an_unresolved_reread_stays_unknown(env: Env) -> None:
    manifest_id = await _stage(env, _mixed())

    class _Down(_LostCommit):
        async def recorded(self, tenant_id: UUID, manifest_id: UUID) -> Recorded:
            raise ConnectionError

    mapping = LeedsMapping(frozenset({"REDACTED"}))
    normalizer = Normalizer(_Down(env, False), GATE, {mapping.source: mapping})
    assert (await normalizer.run(TENANT_A, manifest_id)).outcome is Normalized.UNKNOWN


# --- The database proves the outcomes, whoever writes them (as the real worker) ---

_PAY = (
    "INSERT INTO spa.payment (id, tenant_id, manifest_id, source, period, record_number, "
    "line_number, supplier_status, supplier_name, amount, amount_basis, payment_date, "
    "card_payment) VALUES (gen_random_uuid(), :t, :m, 'leeds-spending', :p, :r, :l, 'BLANK', "
    "NULL, 1, 'as_published', '2026-09-02', false)"
)
_REJECT = (
    "INSERT INTO spa.payment_rejection (tenant_id, manifest_id, record_number, line_number, "
    "code, field, source_fingerprint) VALUES (:t, :m, :r, :l, 'EMPTY_RECORD', NULL, "
    "repeat('a', 64))"
)
_VERIFY = (
    "UPDATE spa.source_manifest SET status = 'VERIFIED', verified_at = clock_timestamp(), "
    "rows_normalized = :n, rows_rejected = :j, normalizer_version = 'leeds-normalizer/1' "
    "WHERE id = :m"
)


async def _forge(
    env: Env,
    manifest_id: UUID,
    payments: list[tuple[int, int]],
    rejections: list[tuple[int, int]],
    counts: tuple[int, int] | None = None,
    period: date = SEPTEMBER,
) -> None:
    async with _worker(env) as connection:
        for record, line in payments:
            await connection.execute(
                text(_PAY), {"t": TENANT_A, "m": manifest_id, "p": period, "r": record, "l": line}
            )
        for record, line in rejections:
            await connection.execute(
                text(_REJECT), {"t": TENANT_A, "m": manifest_id, "r": record, "l": line}
            )
        n, j = counts or (len(payments), len(rejections))
        await connection.execute(text(_VERIFY), {"m": manifest_id, "n": n, "j": j})


async def test_correct_outcomes_written_directly_are_accepted(env: Env) -> None:
    manifest_id = await _stage(env, [row(1), row(2), row(3)])
    await _forge(env, manifest_id, [(1, 2), (2, 3)], [(3, 4)])
    assert (await _manifest(env, manifest_id)).status == "VERIFIED"


@pytest.mark.parametrize(
    ("payments", "rejections", "counts"),
    [
        ([(1, 2), (2, 3), (4, 5)], [], None),  # the same count, a wrong ordinal
        ([(1, 2), (2, 3), (3, 9)], [], None),  # the right ordinal, the wrong line
        ([(1, 2), (2, 3)], [(2, 3)], None),  # one record, two outcomes; 3 has none
        ([(1, 2), (2, 3)], [], None),  # one record without an outcome
        ([(1, 2), (2, 3), (3, 4)], [], (2, 1)),  # forged counts
    ],
)
async def test_outcomes_that_don_t_match_the_staged_records_are_refused(
    env: Env,
    payments: list[tuple[int, int]],
    rejections: list[tuple[int, int]],
    counts: tuple[int, int] | None,
) -> None:
    manifest_id = await _stage(env, [row(1), row(2), row(3)])
    await expect_error(lambda: _forge(env, manifest_id, payments, rejections, counts), RAISED)
    assert await _payments(env, manifest_id) == []


async def test_a_payment_of_another_month_is_refused_by_key(env: Env) -> None:
    manifest_id = await _stage(env, [row(1)])
    await expect_error(lambda: _forge(env, manifest_id, [(1, 2)], [], period=AUGUST), FK)


async def test_outcomes_never_commit_without_the_verification(env: Env) -> None:
    manifest_id = await _stage(env, [row(1)])

    async def unverified() -> None:
        async with _worker(env) as connection:
            await connection.execute(
                text(_PAY), {"t": TENANT_A, "m": manifest_id, "p": SEPTEMBER, "r": 1, "l": 2}
            )

    await expect_error(unverified, RAISED, "verification")
    assert await _payments(env, manifest_id) == []


async def test_outcomes_can_t_be_added_to_a_verified_version(env: Env) -> None:
    manifest_id = await _stage(env, [row(1), row(2)])
    await env.normalizer().run(TENANT_A, manifest_id)

    async def late() -> None:
        async with _worker(env) as connection:
            await connection.execute(
                text(_REJECT), {"t": TENANT_A, "m": manifest_id, "r": 3, "l": 4}
            )

    await expect_error(late, RAISED, "staged, unexpired")


async def test_outcomes_can_t_name_another_tenants_version(env: Env) -> None:
    manifest_id = await _stage(env, [row(1)], tenant=TENANT_B)

    async def foreign() -> None:
        async with _worker(env) as connection:  # as tenant A
            await connection.execute(
                text(_PAY), {"t": TENANT_A, "m": manifest_id, "p": SEPTEMBER, "r": 1, "l": 2}
            )

    await expect_error(foreign, FK)


async def _waits_on_a_lock(env: Env, pid: list[int]) -> None:
    for _ in range(100):
        if pid and await env.sql(
            "SELECT 1 FROM pg_stat_activity WHERE pid = :p AND wait_event_type = 'Lock'",
            p=pid[0],
        ):
            return
        await asyncio.sleep(0.05)
    raise AssertionError("the second writer never waited")


@pytest.mark.parametrize("when", ["before", "after"])  # the first writer's verification
@pytest.mark.parametrize(
    ("first", "second"),
    [(_PAY, _REJECT), (_REJECT, _PAY)],
    ids=["payment-then-rejection", "rejection-then-payment"],
)
async def test_a_second_writer_waits_for_the_first_and_is_refused(
    env: Env, first: str, second: str, when: str
) -> None:
    # R32-01: two direct worker transactions write outcomes for one version. The second
    # must wait for the first and then be refused: it never commits an outcome of its own
    # beside a verification that didn't count it.
    manifest_id = await _stage(env, [row(1), row(2)])
    params = {"t": TENANT_A, "m": manifest_id, "p": SEPTEMBER}
    pid: list[int] = []

    async def late() -> None:
        async with _worker(env) as connection:
            pid.append((await connection.execute(text("SELECT pg_backend_pid()"))).scalar_one())
            await connection.execute(text(second), {**params, "r": 1, "l": 2})

    async with _worker(env) as connection:
        for record in (1, 2):
            await connection.execute(text(first), {**params, "r": record, "l": record + 1})
        counts = (2, 0) if first == _PAY else (0, 2)
        verify = {"m": manifest_id, "n": counts[0], "j": counts[1]}
        if when == "after":
            await connection.execute(text(_VERIFY), verify)
        task = asyncio.ensure_future(late())
        await _waits_on_a_lock(env, pid)
        if when == "before":
            await connection.execute(text(_VERIFY), verify)
    await expect_error(lambda: task, RAISED, "staged, unexpired")

    after = await _manifest(env, manifest_id)
    payments, rejections = await _payments(env, manifest_id), await _rejections(env, manifest_id)
    assert after.status == "VERIFIED"
    assert (after.rows_normalized, after.rows_rejected) == (len(payments), len(rejections))
    assert sorted(o.record_number for o in [*payments, *rejections]) == [1, 2]


# R32-02: which field each code may name, written independently of the migration.
_MATRIX = {
    "WRONG_FIELD_COUNT": {None},
    "EMPTY_RECORD": {None},
    "MISSING_VALUE": {"amount", "payment_date", "card_payment"},
    "INVALID_FORMAT": {"amount", "payment_date", "irrecoverable_vat"},
    "OUT_OF_RANGE": {"amount", "irrecoverable_vat"},
    "INVALID_VALUE": {"card_payment"},
    "TOO_LONG": {"supplier_name", "expense_type", "reference", "service_area", "purpose"},
    "NOT_A_CODE": set(),
}
_NAMED = [None, "amount", "payment_date", "card_payment", "irrecoverable_vat", "supplier_name",
          "expense_type", "reference", "service_area", "purpose", "vendor"]  # fmt: skip


@pytest.mark.parametrize("code", sorted(_MATRIX))
async def test_a_rejection_names_exactly_the_fields_its_code_allows(env: Env, code: str) -> None:
    manifest_id = await _stage(env, [row(1)])
    accepted: set[str | None] = set()
    async with connect(env.cluster, "spa_worker", database=DATABASE) as connection:
        await connection.begin()
        await context.apply(connection, context.TenantContext(TENANT_A, context.AuthMode.SERVICE))
        for field in _NAMED:
            savepoint = await connection.begin_nested()
            try:
                await connection.execute(
                    text(
                        "INSERT INTO spa.payment_rejection (tenant_id, manifest_id, "
                        "record_number, line_number, code, field, source_fingerprint) "
                        "VALUES (:t, :m, 1, 2, :c, :f, repeat('a', 64))"
                    ),
                    {"t": TENANT_A, "m": manifest_id, "c": code, "f": field},
                )
            except DBAPIError as error:
                assert sqlstate(error) == CHECK, error
            else:
                accepted.add(field)
            await savepoint.rollback()
        await connection.rollback()  # never verified: nothing to commit
    assert accepted == _MATRIX[code]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE spa.payment SET amount = 2",
        "DELETE FROM spa.payment",
        "TRUNCATE spa.payment",
        "UPDATE spa.payment_rejection SET code = 'TOO_LONG'",
        "DELETE FROM spa.payment_rejection",
        "DELETE FROM spa.normalized_version",
    ],
)
async def test_outcomes_are_immutable(env: Env, statement: str) -> None:
    manifest_id = await _stage(env, _mixed())
    await env.normalizer().run(TENANT_A, manifest_id)

    async def as_worker() -> None:
        async with _worker(env) as connection:
            await connection.execute(text(statement))

    await expect_error(as_worker, DENIED)  # no grant
    await expect_error(lambda: env.sql(statement), RAISED)  # and the trigger, for the owner


# --- Which version is current (R31-M03) ---


async def _current(env: Env, period: date = SEPTEMBER) -> Any:
    found = await env.sql(
        "SELECT * FROM spa.month_current_version WHERE tenant_id = :t AND period = :p",
        t=TENANT_A,
        p=period,
    )
    return found[0] if found else None


async def test_the_current_version_follows_the_latest_observation(env: Env) -> None:
    body_a, body_b = csv_bytes([row(1)]), csv_bytes([row(1), row(2)])
    a = await env.ingestor(download(body_a)).run(TENANT_A, SEPTEMBER)
    b = await env.ingestor(download(body_b)).run(TENANT_A, SEPTEMBER)
    for result in (a, b):
        assert result.manifest_id is not None
        await env.normalizer().run(TENANT_A, result.manifest_id)
    assert (await _current(env)).manifest_id == b.manifest_id
    back = await env.ingestor(download(body_a)).run(TENANT_A, SEPTEMBER)  # A -> B -> A
    assert back.outcome is Outcome.SAME_VERSION
    current = await _current(env)
    assert (current.manifest_id, current.state) == (a.manifest_id, "CURRENT")
    seqs = [r.observation_seq for r in await env.sql("SELECT * FROM spa.import_run ORDER BY 1")]
    assert sorted(s for s in seqs if s is not None) == [1, 2, 3]
    # The validator offered next time is the same observation.
    started = await PostgresIngestStore(env.worker).start(
        TENANT_A, "leeds-spending", SEPTEMBER, False
    )
    assert started.latest is not None and started.latest.manifest_id == a.manifest_id


async def test_the_order_is_the_order_runs_finish_not_start(env: Env) -> None:
    store = PostgresIngestStore(env.worker)
    first = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    second = await store.start(TENANT_A, "leeds-spending", SEPTEMBER, True)
    await store.stage(_request(second.run_id, csv_bytes([row(1), row(2)])))
    await store.stage(_request(first.run_id, csv_bytes([row(1)])))
    rows = await env.sql(
        "SELECT id, observation_seq, manifest_id FROM spa.import_run ORDER BY observation_seq"
    )
    assert [r.id for r in rows] == [second.run_id, first.run_id]
    assert (await _current(env)).manifest_id == rows[-1].manifest_id


async def test_a_later_failed_run_changes_nothing(env: Env) -> None:
    a = await env.ingestor(download(csv_bytes([row(1)]))).run(TENANT_A, SEPTEMBER)
    from spa.app.ingest import IngestFailedError, Reason

    failed = await env.ingestor(IngestFailedError(Reason.UNAVAILABLE)).run(TENANT_A, SEPTEMBER)
    assert failed.outcome is Outcome.FAILED
    assert (await _current(env)).manifest_id == a.manifest_id


async def test_an_unverified_latest_version_is_pending_with_no_fallback(env: Env) -> None:
    a = await env.ingestor(download(csv_bytes([row(1)]))).run(TENANT_A, SEPTEMBER)
    assert a.manifest_id is not None
    await env.normalizer().run(TENANT_A, a.manifest_id)
    b = await env.ingestor(download(csv_bytes([row(1), row(2)]))).run(TENANT_A, SEPTEMBER)
    current = await _current(env)
    assert (current.manifest_id, current.state) == (b.manifest_id, "PENDING")
    assert await env.sql("SELECT 1 FROM spa.current_payment") == []  # not A's payments
    assert b.manifest_id is not None
    await env.expire(b.manifest_id)
    await StagingPruner(env.staging(), GATE).run()
    assert (await _current(env)).state == "UNAVAILABLE"
    assert await env.sql("SELECT 1 FROM spa.current_payment") == []


async def test_a_304_observation_keeps_the_same_current_version(env: Env) -> None:
    from spa.app.ingest import NotModified

    a = await env.ingestor(download(csv_bytes([row(1)]))).run(TENANT_A, SEPTEMBER)
    assert a.manifest_id is not None
    await env.normalizer().run(TENANT_A, a.manifest_id)
    url = "https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv"
    seen = NotModified(url, '"v1"', a.manifest_id)
    result = await env.ingestor(seen).run(TENANT_A, SEPTEMBER)
    assert result.outcome is Outcome.NOT_MODIFIED
    current = await _current(env)
    assert (current.manifest_id, current.observation_seq, current.state) == (
        a.manifest_id,
        2,
        "CURRENT",
    )


async def test_the_500_view_is_sign_aware(env: Env) -> None:
    amounts = ["500.00", "499.99", "-500.00", "-499.99", "-982410.00", "0"]
    manifest_id = await _stage(env, [row(n, amount=a) for n, a in enumerate(amounts, 1)])
    await env.normalizer().run(TENANT_A, manifest_id)
    found = await env.sql("SELECT amount FROM spa.payment_500 ORDER BY amount")
    assert [r.amount for r in found] == [
        Decimal("-982410.00"),
        Decimal("-500.00"),
        Decimal("500.00"),
    ]
    assert len(await env.sql("SELECT 1 FROM spa.current_payment")) == 6


# --- Who can read payments (R31-M04): real logins ---


async def _as_app(env: Env, settings: dict[str, str], sql: str) -> list[Any]:
    async with connect(env.cluster, "spa_app", database=DATABASE) as connection:
        await connection.begin()
        try:
            for key, value in settings.items():
                await connection.execute(
                    text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value}
                )
            return list((await connection.execute(text(sql))).all())
        finally:
            await connection.rollback()


def _auditor(start: str, end: str, classes: str = "payment") -> dict[str, str]:
    return {
        "app.tenant_id": str(TENANT_A),
        "app.auth_mode": "auditor",
        "app.engagement_id": str(uuid4()),
        "app.eng_from": start,
        "app.eng_to": end,
        "app.eng_classes": classes,
    }


@pytest.fixture
async def dated(env: Env) -> Env:
    # Payments on 31 Aug, 1 Sep, 2 Sep and 30 Sep (one version of September).
    rows = [row(n) for n in range(1, 5)]
    for r, day in zip(rows, ["31/08/2026", "01/09/2026", "02/09/2026", "30/09/2026"], strict=True):
        r[8] = day
    manifest_id = await _stage(env, rows)
    await env.normalizer().run(TENANT_A, manifest_id)
    return env


_DATES = "SELECT payment_date FROM spa.payment ORDER BY payment_date"


async def test_members_see_every_payment_of_their_tenant(dated: Env) -> None:
    found = await _as_app(
        dated, {"app.tenant_id": str(TENANT_A), "app.auth_mode": "member"}, _DATES
    )
    assert len(found) == 4


async def test_the_worker_login_sees_them_as_service(dated: Env) -> None:
    async with _worker(dated) as connection:
        assert len((await connection.execute(text(_DATES))).all()) == 4


async def test_an_auditor_sees_exactly_the_engagement_period_inclusive(dated: Env) -> None:
    found = await _as_app(dated, _auditor("2026-09-01", "2026-09-02"), _DATES)
    assert [r.payment_date for r in found] == [date(2026, 9, 1), date(2026, 9, 2)]


@pytest.mark.parametrize(
    "settings",
    [
        {"app.tenant_id": str(TENANT_A)},  # no mode
        {"app.tenant_id": str(TENANT_A), "app.auth_mode": "superuser"},  # unknown mode
        {"app.tenant_id": str(TENANT_A), "app.auth_mode": "auditor"},  # no engagement
        {**_auditor("2026-09-01", "2026-09-30"), "app.eng_classes": ""},  # no classes
        {**_auditor("2026-09-01", "2026-09-30"), "app.engagement_id": ""},  # no id
        {**_auditor("2026-09-01", "2026-09-30"), "app.eng_from": ""},  # no period start
        _auditor("2026-09-01", "2026-09-30", classes="invoice,case"),  # not payments
        _auditor("2026-10-01", "2026-10-31"),  # outside the period
        {**_auditor("2026-01-01", "2026-12-31"), "app.tenant_id": str(TENANT_B)},  # wrong tenant
        {"app.tenant_id": str(TENANT_B), "app.auth_mode": "member"},  # another tenant's member
    ],
)
async def test_everyone_else_sees_nothing(dated: Env, settings: dict[str, str]) -> None:
    assert await _as_app(dated, settings, _DATES) == []


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1 FROM spa.payment_rejection",
        "SELECT 1 FROM spa.normalized_version",
        "SELECT 1 FROM spa.month_current_version",
        "SELECT 1 FROM spa.current_payment",
        "SELECT 1 FROM spa.payment_500",
        "SELECT 1 FROM spa.raw_row",
        "SELECT 1 FROM spa.source_manifest",
        "SELECT 1 FROM spa.import_run",
        "INSERT INTO spa.payment (id) VALUES (gen_random_uuid())",
        "UPDATE spa.payment SET amount = 1",
        "DELETE FROM spa.payment",
    ],
)
async def test_the_app_reaches_payments_only_through_the_base_table(dated: Env, sql: str) -> None:
    member = {"app.tenant_id": str(TENANT_A), "app.auth_mode": "member"}
    await expect_error(lambda: _as_app(dated, member, sql), DENIED)


# --- Logs ---


async def test_no_value_reaches_the_logs(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    rows = _mixed()
    rows[8][13] = MARKER  # on a rejected record too
    manifest_id = await _stage(env, rows)
    with caplog.at_level(logging.DEBUG):
        await env.normalizer().run(TENANT_A, manifest_id)
        await env.normalizer().run(TENANT_A, uuid4())
    assert MARKER not in caplog.text
    assert "Synthetic purpose" not in caplog.text and "12,00" not in caplog.text
    fingerprints = [r.source_fingerprint for r in await _rejections(env, manifest_id)]
    assert not any(f in caplog.text for f in fingerprints)
