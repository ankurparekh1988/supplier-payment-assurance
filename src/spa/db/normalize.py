"""PostgreSQL store for normalization, as the worker.

One bounded transaction per version (2 s per statement and lock wait, 10 s overall):
the period's advisory lock (the same key as ingestion), then the manifest row, then its
staged rows. Deadlines are checked by the database clock after the locks, after the
read and in the statement that verifies. Payments, rejections, the move to VERIFIED and
the audit row commit together or not at all; the database refuses outcomes that don't
match the staged records one to one, and refuses outcomes without the verification.
"""

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Final, TypeVar
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.ingest import CommitUnknownError, Record, TenantInactiveError
from spa.app.lifecycle import WindowClosedError
from spa.app.normalize import (
    Accepted,
    Classifier,
    MappingReviewRequiredError,
    NoMappingError,
    Outcomes,
    Recorded,
    Rejected,
    StagingIncompleteError,
    Verified,
    Version,
    VersionDeletedError,
    VersionExpiredError,
    VersionNotFoundError,
    VersionState,
    source_fingerprint,
)
from spa.db.outbox import bounded
from spa.db.source_scope import before, lock_period, require_active, use_tenant
from spa.db.statistics import require_statistics

NORMALIZE_ACTOR: Final = "service:normalize"
READ_BATCH: Final = 10_000
"""Staged rows per read statement, by record number (each under the 2 s limit)."""
WRITE_BATCH: Final = 5_000
"""Outcomes per insert statement (not a checkpoint: one transaction). Each statement also
runs the outcome guard once, so fewer, larger statements save time: 62 statements at the
100,000-record cap instead of 142. The largest took 0.39 s against the 2 s limit."""
CLASSIFY_CHUNK: Final = 10_000
"""Records classified at a time, overlapping the previous chunk's writes."""

_FIND = text("SELECT source, period FROM spa.source_manifest WHERE tenant_id = :t AND id = :id")
_LOCK = text(
    "SELECT status, raw_disposition, source, period, sha256, rows_staged, raw_delete_by, "
    "rows_normalized, rows_rejected, normalizer_version FROM spa.source_manifest "
    "WHERE tenant_id = :t AND id = :id FOR UPDATE"
)
_SHARE = text(
    "SELECT status, raw_disposition, rows_normalized, rows_rejected, normalizer_version "
    "FROM spa.source_manifest WHERE tenant_id = :t AND id = :id FOR SHARE"
)
_READ = text(
    "SELECT record_number, line_number, fields FROM spa.raw_row "
    "WHERE tenant_id = :t AND manifest_id = :id AND record_number > :after "
    "ORDER BY record_number LIMIT :limit"
)
# One statement per batch, from typed parallel arrays (exact values, no text round trip).
_INSERT_PAYMENTS = text(
    "INSERT INTO spa.payment (id, tenant_id, manifest_id, source, period, record_number, "
    "line_number, supplier_status, supplier_name, amount, amount_basis, payment_date, "
    "expense_type, reference, irrecoverable_vat, card_payment, service_area, purpose) "
    "SELECT u.id, :t, :id, :source, :period, u.record_number, u.line_number, u.status, "
    "u.name, u.amount, u.basis, u.payment_date, u.expense_type, u.reference, u.vat, u.card, "
    "u.service_area, u.purpose FROM unnest(CAST(:ids AS uuid[]), CAST(:records AS integer[]), "
    "CAST(:lines AS integer[]), CAST(:statuses AS text[]), CAST(:names AS text[]), "
    "CAST(:amounts AS numeric[]), CAST(:bases AS text[]), CAST(:dates AS date[]), "
    "CAST(:expense_types AS text[]), CAST(:references AS text[]), CAST(:vats AS numeric[]), "
    "CAST(:cards AS boolean[]), CAST(:service_areas AS text[]), CAST(:purposes AS text[])) "
    "AS u (id, record_number, line_number, status, name, amount, basis, payment_date, "
    "expense_type, reference, vat, card, service_area, purpose)"
)
_INSERT_REJECTIONS = text(
    "INSERT INTO spa.payment_rejection (tenant_id, manifest_id, record_number, line_number, "
    "code, field, source_fingerprint) "
    "SELECT :t, :id, u.record_number, u.line_number, u.code, u.field, u.fingerprint "
    "FROM unnest(CAST(:records AS integer[]), CAST(:lines AS integer[]), "
    "CAST(:codes AS text[]), CAST(:fields AS text[]), CAST(:fingerprints AS text[])) "
    "AS u (record_number, line_number, code, field, fingerprint)"
)
# The clock in the statement itself, and again in the trigger that proves the outcomes.
_VERIFY = text(
    "UPDATE spa.source_manifest SET status = 'VERIFIED', verified_at = clock_timestamp(), "
    "rows_normalized = :normalized, rows_rejected = :rejected, normalizer_version = :version "
    "WHERE tenant_id = :t AND id = :id AND status = 'STAGED' "
    "AND clock_timestamp() < raw_delete_by RETURNING id"
)
_AUDIT = text(
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, before_state, after_state) VALUES (:t, 'SERVICE', :actor, "
    "'source.normalized', 'source_manifest', :id, 'SUCCEEDED', 'STAGED', 'VERIFIED')"
)

_T = TypeVar("_T")


@dataclass(frozen=True, slots=True)
class _Chunk:
    # One chunk's insert parameters, ready to execute, and its counts.
    payments: list[dict[str, Any]]
    rejections: list[dict[str, Any]]
    normalized: int
    rejected: int


def _parameters(version: Version, outcomes: Outcomes) -> _Chunk:
    key = {"t": version.tenant_id, "id": version.manifest_id}
    accepted, rejected = outcomes.accepted, outcomes.rejected
    payments = [
        {
            **key,
            "source": version.source,
            "period": version.period,
            **_payments(accepted[start : start + WRITE_BATCH]),
        }
        for start in range(0, len(accepted), WRITE_BATCH)
    ]
    rejections = [
        {**key, **_rejections(version, rejected[start : start + WRITE_BATCH])}
        for start in range(0, len(rejected), WRITE_BATCH)
    ]
    return _Chunk(payments, rejections, len(accepted), len(rejected))


async def _prepare(classifier: Classifier, version: Version, chunk: list[Record]) -> _Chunk:
    # Classification and parameter building both run off the event loop, overlapping
    # the previous chunk's writes.
    outcomes = await classifier.classify(version, chunk)
    return await asyncio.to_thread(_parameters, version, outcomes)


async def _write(connection: AsyncConnection, chunk: _Chunk, deadline: datetime) -> None:
    # The clock before each chunk, so a deadline passing mid-way reads as expiry; the
    # insert guard and the verifying statement check it again.
    if not await before(connection, deadline):
        raise VersionExpiredError
    for parameters in chunk.payments:
        await connection.execute(_INSERT_PAYMENTS, parameters)
    for parameters in chunk.rejections:
        await connection.execute(_INSERT_REJECTIONS, parameters)


async def _settle(task: "asyncio.Future[_Chunk]") -> None:
    # A write failed while a chunk was being classified: let the thread finish and
    # retrieve its outcome, so nothing is left running or unobserved.
    if not task.done():
        await asyncio.wait({task})
    if not task.cancelled():
        task.exception()


def _verified(row: Any) -> Verified:
    return Verified(row.rows_normalized, row.rows_rejected, row.normalizer_version, already=True)


def _state(status: str, disposition: str | None) -> VersionState:
    if status == "RAW_DELETED":
        if disposition == "VERIFIED_DELETED":
            return VersionState.VERIFIED_DELETED
        return VersionState.EXPIRED_UNVERIFIED
    return VersionState(status)


def _payments(accepted: list[Accepted]) -> dict[str, list[Any]]:
    # Money is bound as its exact Decimal; nothing passes through a float.
    return {
        "ids": [uuid4() for _ in accepted],
        "records": [a.record_number for a in accepted],
        "lines": [a.line_number for a in accepted],
        "statuses": [a.supplier_status.value for a in accepted],
        "names": [a.payment.supplier_name for a in accepted],
        "amounts": [a.payment.amount.amount for a in accepted],
        "bases": [a.payment.amount_basis for a in accepted],
        "dates": [a.payment.payment_date for a in accepted],
        "expense_types": [a.payment.expense_type for a in accepted],
        "references": [a.payment.reference for a in accepted],
        "vats": [
            None if a.irrecoverable_vat is None else a.irrecoverable_vat.amount for a in accepted
        ],
        "cards": [a.card_payment for a in accepted],
        "service_areas": [a.service_area for a in accepted],
        "purposes": [a.purpose for a in accepted],
    }


def _rejections(version: Version, rejected: list[Rejected]) -> dict[str, list[Any]]:
    return {
        "records": [r.record_number for r in rejected],
        "lines": [r.line_number for r in rejected],
        "codes": [r.code.value for r in rejected],
        "fields": [None if r.field is None else r.field.value for r in rejected],
        "fingerprints": [
            source_fingerprint(
                version.tenant_id, version.source, version.period, version.sha256, r.record_number
            )
            for r in rejected
        ],
    }


class PostgresNormalizeStore:
    """The worker's normalization transactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
        """
        self._engine = engine

    async def normalize(
        self, tenant_id: UUID, manifest_id: UUID, classifier: Classifier
    ) -> Verified:
        """Lock the version, read every staged row, classify, write and verify, atomically.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.
            classifier (Classifier): Classifies the records; called with the locks held.

        Returns:
            Verified: The recorded evidence; ``already`` if it was verified before.

        Raises:
            VersionNotFoundError: No such version.
            VersionExpiredError: Its deadline passed (rolled back).
            VersionDeletedError: Its rows were deleted unverified.
            StagingIncompleteError: Its staged rows aren't exactly 1..N (rolled back).
            TenantInactiveError: The tenant isn't ACTIVE (rolled back).
            CommitUnknownError: The commit outcome is unknown.
        """
        return await self._atomic(lambda c: self._normalize(c, tenant_id, manifest_id, classifier))

    async def recorded(self, tenant_id: UUID, manifest_id: UUID) -> Recorded:
        """Re-read the version under the same locks, so an in-flight commit resolves first.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The version.

        Returns:
            Recorded: Its state and evidence.
        """
        async with bounded(self._engine) as connection:
            await use_tenant(connection, tenant_id)
            found = (await connection.execute(_FIND, {"t": tenant_id, "id": manifest_id})).first()
            if found is None:
                return Recorded(VersionState.NOT_FOUND)
            await lock_period(connection, tenant_id, found.source, found.period)
            row = (await connection.execute(_SHARE, {"t": tenant_id, "id": manifest_id})).one()
        state = _state(row.status, row.raw_disposition)
        if state in (VersionState.VERIFIED, VersionState.VERIFIED_DELETED):
            return Recorded(state, _verified(row))
        return Recorded(state)

    async def _atomic(self, work: Callable[[AsyncConnection], Awaitable[_T]]) -> _T:
        # One bounded transaction. An error once the commit has begun leaves its outcome
        # unknown, so it is never reported as a rollback.
        committing = False
        try:
            async with bounded(self._engine) as connection:
                done = await work(connection)
                committing = True  # leaving the block commits
        except (
            VersionNotFoundError,
            VersionExpiredError,
            VersionDeletedError,
            StagingIncompleteError,
            TenantInactiveError,
            MappingReviewRequiredError,
            NoMappingError,
            WindowClosedError,
        ):
            raise
        except Exception as exc:
            # Includes the overall deadline expiring (TimeoutError) mid-commit.
            if committing:
                raise CommitUnknownError from exc
            raise
        return done

    async def _normalize(
        self,
        connection: AsyncConnection,
        tenant_id: UUID,
        manifest_id: UUID,
        classifier: Classifier,
    ) -> Verified:
        key = {"t": tenant_id, "id": manifest_id}
        await use_tenant(connection, tenant_id)
        # Source and month are immutable provenance: safe to read before the locks.
        found = (await connection.execute(_FIND, key)).first()
        if found is None:
            raise VersionNotFoundError
        await lock_period(connection, tenant_id, found.source, found.period)
        row = (await connection.execute(_LOCK, key)).one()
        await require_active(connection, tenant_id)
        state = _state(row.status, row.raw_disposition)
        if state in (VersionState.VERIFIED, VersionState.VERIFIED_DELETED):
            return _verified(row)
        if state is VersionState.EXPIRED_UNVERIFIED:
            raise VersionDeletedError
        if not await before(connection, row.raw_delete_by):
            raise VersionExpiredError
        version = Version(
            tenant_id, manifest_id, row.source, row.period, row.sha256, row.rows_staged
        )
        records = await self._read(connection, version)
        if not await before(connection, row.raw_delete_by):
            raise VersionExpiredError
        normalizer = await classifier.prepare(version, records)
        # Last before the first write: a verified version above returned without one.
        await require_statistics(connection, "normalize")
        normalized, rejected = await self._classify_and_write(
            connection, version, records, classifier, row.raw_delete_by
        )
        del records
        verified = await connection.execute(
            _VERIFY,
            {**key, "normalized": normalized, "rejected": rejected, "version": normalizer},
        )
        if verified.one_or_none() is None:
            # The row is locked by this transaction, so only the deadline can have moved.
            raise VersionExpiredError
        await connection.execute(_AUDIT, {**key, "actor": NORMALIZE_ACTOR})
        return Verified(normalized, rejected, normalizer)

    async def _classify_and_write(
        self,
        connection: AsyncConnection,
        version: Version,
        records: list[Record],
        classifier: Classifier,
        deadline: datetime,
    ) -> tuple[int, int]:
        # Chunk k is classified in a thread while chunk k-1's outcomes are written: the
        # same single transaction, overlapped. Returns (payments, rejections) written.
        normalized = rejected = 0
        pending: _Chunk | None = None
        for start in range(0, len(records), CLASSIFY_CHUNK):
            chunk = records[start : start + CLASSIFY_CHUNK]
            task = asyncio.ensure_future(_prepare(classifier, version, chunk))
            try:
                if pending is not None:
                    await _write(connection, pending, deadline)
            except BaseException:
                await _settle(task)
                raise
            pending = await task
            normalized += pending.normalized
            rejected += pending.rejected
        if pending is not None:
            await _write(connection, pending, deadline)
        return normalized, rejected

    @staticmethod
    async def _read(connection: AsyncConnection, version: Version) -> list[Record]:
        # Exactly records 1..N, in order: a gap, a short read or an extra row refuses.
        records: list[Record] = []
        after = 0
        while True:
            batch = (
                await connection.execute(
                    _READ,
                    {
                        "t": version.tenant_id,
                        "id": version.manifest_id,
                        "after": after,
                        "limit": READ_BATCH,
                    },
                )
            ).all()
            for row in batch:
                if row.record_number != len(records) + 1:
                    raise StagingIncompleteError
                records.append(Record(row.record_number, row.line_number, tuple(row.fields)))
            if len(batch) < READ_BATCH:
                break
            after = records[-1].record_number
        if len(records) != version.rows_staged:
            raise StagingIncompleteError
        return records
