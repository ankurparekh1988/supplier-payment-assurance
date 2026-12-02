"""PostgreSQL stores for ingestion and raw staging retention, as the worker.

Every transaction is short and bounded (2 s per statement and lock wait, 10 s overall)
and none spans a network call. Staging takes a transaction-scoped advisory lock on
(tenant, source, period), then locks its own run row, so two runs of one period
serialize; the unique constraints stay the authority. A manifest is always locked
before its rows (staging, reading and pruning alike). Times come from the database.
"""

# SQL here is assembled from module constants only, never from input; values are bound.
# ruff: noqa: S608

import hashlib
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.ingest import (
    CommitUnknownError,
    NotModified,
    Observation,
    Outcome,
    Reason,
    Record,
    RunExpiredError,
    RunNotOwnedError,
    Staged,
    StageRequest,
    Started,
    TenantInactiveError,
)
from spa.app.staging import Disposition, StagingUnavailableError, Step
from spa.db import context
from spa.db.outbox import bounded

INGEST_ACTOR: Final = "service:ingest"
RUN_DEADLINE_MINUTES: Final = 10
"""How long a run may own its period before another run may abandon it."""
INSERT_BATCH: Final = 1_000
"""Rows per insert statement inside the staging transaction (not a checkpoint)."""

_TENANT_ACTIVE = text("SELECT status = 'ACTIVE' FROM spa.tenant WHERE id = :tenant_id")
_ABANDON = text(
    "UPDATE spa.import_run SET outcome = 'FAILED', reason = 'abandoned', finished_at = now() "
    "WHERE tenant_id = :tenant_id AND source = :source AND period = :period "
    "AND outcome = 'RUNNING' AND deadline_at <= now()"
)
_START = text(
    "INSERT INTO spa.import_run (id, tenant_id, source, period, force_fetch, deadline_at) "
    "VALUES (:id, :tenant_id, :source, :period, :force, "
    f"now() + interval '{RUN_DEADLINE_MINUTES} minutes')"
)
_LATEST = text(
    "SELECT observed_url, observed_etag, manifest_id FROM spa.import_run "
    "WHERE tenant_id = :tenant_id AND source = :source AND period = :period "
    "AND outcome IN ('STAGED_NEW_VERSION', 'SAME_VERSION', 'NOT_MODIFIED') "
    "ORDER BY finished_at DESC, id LIMIT 1"
)
_LOCK_RUN = text(
    "SELECT outcome, deadline_at > now() AS live FROM spa.import_run "
    "WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE"
)
_SAME = text(
    "SELECT id, version FROM spa.source_manifest "
    "WHERE tenant_id = :tenant_id AND source = :source AND period = :period "
    "AND sha256 = :sha256"
)
_NEXT_VERSION = text(
    "SELECT coalesce(max(version), 0) + 1 FROM spa.source_manifest "
    "WHERE tenant_id = :tenant_id AND source = :source AND period = :period"
)
_INSERT_MANIFEST = text(
    "INSERT INTO spa.source_manifest (id, tenant_id, source, period, version, origin_run_id, "
    "resource_name, resource_url, fetched_at, etag, last_modified, sha256, byte_size, "
    "encoding, header_fingerprint, raw_header_fingerprint, adapter_version, licence, "
    "licence_evidence_url, attribution, publisher_statement, rows_read, rows_staged, "
    "raw_delete_by) VALUES (:id, :tenant_id, :source, :period, :version, :run_id, "
    ":resource_name, :url, :fetched_at, :etag, :last_modified, :sha256, :byte_size, "
    ":encoding, :header_fingerprint, :raw_header_fingerprint, :adapter_version, :licence, "
    ":evidence_url, :attribution, :statement, :rows, :rows, now() + interval '168 hours')"
)
_INSERT_ROWS = text(
    "INSERT INTO spa.raw_row (tenant_id, manifest_id, record_number, line_number, fields) "
    "VALUES (:tenant_id, :manifest_id, :record_number, :line_number, :fields)"
)
_COUNT_ROWS = text(
    "SELECT count(*) FROM spa.raw_row WHERE tenant_id = :tenant_id AND manifest_id = :manifest_id"
)
_AUDIT = text(
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, reason, before_state, after_state) VALUES (:tenant_id, 'SERVICE', "
    ":actor, :action, 'source_manifest', :id, 'SUCCEEDED', :reason, :before, :after)"
)
_FINISH = text(
    "UPDATE spa.import_run SET outcome = :outcome, manifest_id = :manifest_id, "
    "finished_at = now(), observed_url = :url, observed_status = :status, "
    "observed_etag = :etag, observed_last_modified = :last_modified, "
    "observed_sha256 = :sha256 "
    "WHERE tenant_id = :tenant_id AND id = :id AND outcome = 'RUNNING' RETURNING id"
)
_FAIL = text(
    "UPDATE spa.import_run SET outcome = 'FAILED', reason = :reason, finished_at = now(), "
    "observed_url = :url, observed_status = :status "
    "WHERE tenant_id = :tenant_id AND id = :id AND outcome = 'RUNNING' RETURNING id"
)
_OUTCOME = text(
    "SELECT outcome, manifest_id FROM spa.import_run WHERE tenant_id = :tenant_id AND id = :id"
)

# Retention. The manifest is locked first, then its rows.
_TENANTS = text("SELECT id FROM spa.tenant ORDER BY id")
_DUE = text(
    "SELECT id FROM spa.source_manifest WHERE tenant_id = :tenant_id "
    "AND (status = 'VERIFIED' OR (status = 'STAGED' AND now() >= raw_delete_by)) "
    "ORDER BY raw_delete_by, id LIMIT :limit"
)
_LOCK_MANIFEST = text(
    "SELECT status, rows_staged, now() >= raw_delete_by AS expired FROM spa.source_manifest "
    "WHERE tenant_id = :tenant_id AND id = :id FOR UPDATE"
)
_DELETE_BATCH = text(
    "DELETE FROM spa.raw_row WHERE tenant_id = :tenant_id AND manifest_id = :id "
    "AND record_number IN (SELECT record_number FROM spa.raw_row "
    "WHERE tenant_id = :tenant_id AND manifest_id = :id ORDER BY record_number LIMIT :batch)"
)
_ANY_LEFT = text(
    "SELECT EXISTS (SELECT 1 FROM spa.raw_row WHERE tenant_id = :tenant_id AND manifest_id = :id)"
)
_COMPLETE = text(
    "UPDATE spa.source_manifest SET status = 'RAW_DELETED', raw_disposition = :disposition, "
    "raw_deleted_at = now(), raw_deleted_rows = rows_staged "
    "WHERE tenant_id = :tenant_id AND id = :id"
)
_OVERDUE = text(
    "SELECT count(*) FROM spa.source_manifest "
    "WHERE status <> 'RAW_DELETED' AND now() >= raw_delete_by"
)
_LOCK_FOR_READ = text(
    "SELECT status = 'STAGED' AND now() < raw_delete_by AS readable FROM spa.source_manifest "
    "WHERE tenant_id = :tenant_id AND id = :id FOR SHARE"
)
_READ_ROWS = text(
    "SELECT record_number, line_number, fields FROM spa.raw_row "
    "WHERE tenant_id = :tenant_id AND manifest_id = :id ORDER BY record_number"
)


def advisory_key(tenant_id: UUID, source: str, period: date) -> int:
    """Return a stable 64-bit lock key for one tenant, source and period.

    Length-prefixed parts, so no two different triples share an encoding. A hash
    collision would only serialize two unrelated runs; the constraints still decide.

    Args:
        tenant_id (UUID): The tenant.
        source (str): The source key.
        period (date): The period.

    Returns:
        int: A signed 64-bit key for ``pg_advisory_xact_lock``.
    """
    digest = hashlib.sha256()
    for part in (str(tenant_id), source, period.isoformat()):
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big") + encoded)
    return int.from_bytes(digest.digest()[:8], "big", signed=True)


async def _use_tenant(connection: AsyncConnection, tenant_id: UUID) -> None:
    await context.apply(connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE))


async def _require_active(connection: AsyncConnection, tenant_id: UUID) -> None:
    active = (await connection.execute(_TENANT_ACTIVE, {"tenant_id": tenant_id})).scalar()
    if not active:
        raise TenantInactiveError


class PostgresIngestStore:
    """The worker's ingestion transactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
        """
        self._engine = engine

    async def start(self, tenant_id: UUID, source: str, period: date, force: bool) -> Started:
        """Abandon expired runs of this period, then record a new RUNNING run.

        A run still within its deadline is never abandoned.

        Args:
            tenant_id (UUID): The tenant.
            source (str): The source key.
            period (date): First day of the month.
            force (bool): Whether this run fetches unconditionally.

        Returns:
            Started: The new run and the last successful observation.

        Raises:
            TenantInactiveError: If the tenant isn't ACTIVE.
        """
        run_id = uuid4()
        params = {"tenant_id": tenant_id, "source": source, "period": period}
        async with bounded(self._engine) as connection:
            await _use_tenant(connection, tenant_id)
            await _require_active(connection, tenant_id)
            await connection.execute(_ABANDON, params)
            await connection.execute(_START, {**params, "id": run_id, "force": force})
            row = (await connection.execute(_LATEST, params)).one_or_none()
        latest = None
        if row is not None and row.observed_url is not None:
            latest = Observation(row.observed_url, row.observed_etag, row.manifest_id)
        return Started(run_id, latest)

    async def stage(self, request: StageRequest) -> Staged:
        """Stage a new version, or match an existing one, and finish the run, atomically.

        Args:
            request (StageRequest): The parsed file and its provenance.

        Returns:
            Staged: The outcome, manifest and version.

        Raises:
            TenantInactiveError: The tenant stopped being ACTIVE (rolled back).
            RunNotOwnedError: The run isn't RUNNING any more (rolled back).
            RunExpiredError: The run's deadline passed (rolled back).
            CommitUnknownError: The commit outcome is unknown.
        """
        committing = False
        try:
            async with bounded(self._engine) as connection:
                staged = await self._stage(connection, request)
                committing = True  # leaving the block commits
        except (TenantInactiveError, RunNotOwnedError, RunExpiredError):
            raise
        except Exception as exc:
            # Includes the overall deadline expiring (TimeoutError) mid-commit.
            if committing:
                raise CommitUnknownError from exc
            raise
        return staged

    async def _stage(self, connection: AsyncConnection, request: StageRequest) -> Staged:
        tenant_id, spec = request.tenant_id, request.spec
        key = {"tenant_id": tenant_id, "source": spec.source, "period": request.period}
        await _use_tenant(connection, tenant_id)
        await _require_active(connection, tenant_id)
        await connection.execute(
            text("SELECT pg_advisory_xact_lock(:key)"),
            {"key": advisory_key(tenant_id, spec.source, request.period)},
        )
        run = (
            await connection.execute(_LOCK_RUN, {"tenant_id": tenant_id, "id": request.run_id})
        ).one()
        if run.outcome != Outcome.RUNNING.value:
            raise RunNotOwnedError
        if not run.live:
            raise RunExpiredError
        same = (await connection.execute(_SAME, {**key, "sha256": request.sha256})).one_or_none()
        if same is not None:
            outcome, manifest_id, version = Outcome.SAME_VERSION, same.id, same.version
        else:
            outcome, manifest_id = Outcome.STAGED_NEW_VERSION, uuid4()
            version = (await connection.execute(_NEXT_VERSION, key)).scalar_one()
            await self._insert(connection, request, manifest_id, version)
        finished = await connection.execute(
            _FINISH,
            {
                "tenant_id": tenant_id,
                "id": request.run_id,
                "outcome": outcome.value,
                "manifest_id": manifest_id,
                "url": request.url,
                "status": 200,
                "etag": request.etag,
                "last_modified": request.last_modified,
                "sha256": request.sha256,
            },
        )
        if finished.one_or_none() is None:
            raise RunNotOwnedError
        return Staged(outcome, manifest_id, version)

    async def _insert(
        self, connection: AsyncConnection, request: StageRequest, manifest_id: UUID, version: int
    ) -> None:
        spec, parsed, tenant_id = request.spec, request.parsed, request.tenant_id
        rows = len(parsed.records)
        await connection.execute(
            _INSERT_MANIFEST,
            {
                "id": manifest_id,
                "tenant_id": tenant_id,
                "source": spec.source,
                "period": request.period,
                "version": version,
                "run_id": request.run_id,
                "resource_name": request.resource_name,
                "url": request.url,
                "fetched_at": request.fetched_at,
                "etag": request.etag,
                "last_modified": request.last_modified,
                "sha256": request.sha256,
                "byte_size": request.byte_size,
                "encoding": parsed.encoding,
                "header_fingerprint": parsed.header_fingerprint,
                "raw_header_fingerprint": parsed.raw_header_fingerprint,
                "adapter_version": spec.adapter_version,
                "licence": spec.licence.licence,
                "evidence_url": spec.licence.evidence_url,
                "attribution": spec.licence.attribution,
                "statement": spec.licence.publisher_statement,
                "rows": rows,
            },
        )
        for start in range(0, rows, INSERT_BATCH):
            batch = parsed.records[start : start + INSERT_BATCH]
            await connection.execute(_INSERT_ROWS, [_row(tenant_id, manifest_id, r) for r in batch])
        counted = (
            await connection.execute(
                _COUNT_ROWS, {"tenant_id": tenant_id, "manifest_id": manifest_id}
            )
        ).scalar_one()
        if counted != rows:
            raise RuntimeError("staged row count doesn't match the records read")
        await connection.execute(
            _AUDIT,
            {
                "tenant_id": tenant_id,
                "actor": INGEST_ACTOR,
                "action": "source.version_staged",
                "id": manifest_id,
                "reason": None,
                "before": None,
                "after": "STAGED",
            },
        )

    async def not_modified(self, tenant_id: UUID, run_id: UUID, seen: NotModified) -> bool:
        """Finish the run as NOT_MODIFIED, pointing at the observed version.

        Args:
            tenant_id (UUID): The tenant.
            run_id (UUID): The run.
            seen (NotModified): The 304 and the version it confirms.

        Returns:
            bool: True if the run was still RUNNING and is now finished.
        """
        async with bounded(self._engine) as connection:
            await _use_tenant(connection, tenant_id)
            finished = await connection.execute(
                _FINISH,
                {
                    "tenant_id": tenant_id,
                    "id": run_id,
                    "outcome": Outcome.NOT_MODIFIED.value,
                    "manifest_id": seen.manifest_id,
                    "url": seen.url,
                    "status": 304,
                    "etag": seen.etag,
                    "last_modified": None,
                    "sha256": None,
                },
            )
            return finished.one_or_none() is not None

    async def fail(
        self, tenant_id: UUID, run_id: UUID, reason: Reason, url: str | None, status: int | None
    ) -> bool:
        """Finish the run as FAILED if it is still RUNNING; a success is never overwritten.

        Args:
            tenant_id (UUID): The tenant.
            run_id (UUID): The run.
            reason (Reason): Why.
            url (str | None): The validated resource URL, if known.
            status (int | None): The last HTTP status, if any.

        Returns:
            bool: True if this call finished the run.
        """
        async with bounded(self._engine) as connection:
            await _use_tenant(connection, tenant_id)
            finished = await connection.execute(
                _FAIL,
                {
                    "tenant_id": tenant_id,
                    "id": run_id,
                    "reason": reason.value,
                    "url": url,
                    "status": status,
                },
            )
            return finished.one_or_none() is not None

    async def outcome(self, tenant_id: UUID, run_id: UUID) -> tuple[Outcome, UUID | None]:
        """Re-read the run's outcome and manifest.

        Args:
            tenant_id (UUID): The tenant.
            run_id (UUID): The run.

        Returns:
            tuple[Outcome, UUID | None]: The outcome and manifest, if any.
        """
        async with bounded(self._engine) as connection:
            await _use_tenant(connection, tenant_id)
            row = (await connection.execute(_OUTCOME, {"tenant_id": tenant_id, "id": run_id})).one()
        return Outcome(row.outcome), row.manifest_id


def _row(tenant_id: UUID, manifest_id: UUID, record: Record) -> dict[str, Any]:
    return {
        "tenant_id": tenant_id,
        "manifest_id": manifest_id,
        "record_number": record.record_number,
        "line_number": record.line_number,
        "fields": list(record.fields),
    }


class PostgresStagingTransaction:
    """One staging retention or read transaction."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Wrap a connection inside a transaction the store owns.

        Args:
            connection (AsyncConnection): The connection.
        """
        self._connection = connection

    async def tenants(self) -> list[UUID]:
        """Every tenant id.

        Returns:
            list[UUID]: The ids.
        """
        return list((await self._connection.execute(_TENANTS)).scalars())

    async def due(self, tenant_id: UUID, limit: int) -> list[UUID]:
        """Manifests whose rows are due for deletion, earliest deadline first.

        Args:
            tenant_id (UUID): The tenant.
            limit (int): At most this many.

        Returns:
            list[UUID]: Verified manifests, and staged ones past their deadline.
        """
        await _use_tenant(self._connection, tenant_id)
        found = await self._connection.execute(_DUE, {"tenant_id": tenant_id, "limit": limit})
        return list(found.scalars())

    async def delete_batch(self, tenant_id: UUID, manifest_id: UUID, batch: int) -> Step:
        """Lock the manifest, recheck it, delete a batch, and complete it if none remain.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The manifest.
            batch (int): At most this many rows.

        Returns:
            Step: Rows deleted, and the disposition if the manifest was completed.
        """
        await _use_tenant(self._connection, tenant_id)
        params = {"tenant_id": tenant_id, "id": manifest_id}
        manifest = (await self._connection.execute(_LOCK_MANIFEST, params)).one_or_none()
        if manifest is None:
            return Step(0, None)
        if manifest.status == "VERIFIED":
            disposition = Disposition.VERIFIED_DELETED
        elif manifest.status == "STAGED" and manifest.expired:
            disposition = Disposition.EXPIRED_UNVERIFIED
        else:
            return Step(0, None)  # not (or no longer) due
        deleted = (
            await self._connection.execute(_DELETE_BATCH, {**params, "batch": batch})
        ).rowcount
        if (await self._connection.execute(_ANY_LEFT, params)).scalar_one():
            return Step(deleted, None)
        await self._connection.execute(_COMPLETE, {**params, "disposition": disposition.value})
        await self._connection.execute(
            _AUDIT,
            {
                "tenant_id": tenant_id,
                "actor": INGEST_ACTOR,
                "action": "source.staging_deleted",
                "id": manifest_id,
                "reason": disposition.value.lower(),
                "before": manifest.status,
                "after": "RAW_DELETED",
            },
        )
        return Step(deleted, disposition)

    async def overdue(self) -> int:
        """Manifests past their deadline still holding rows, across tenants.

        Runs per tenant under row-level security; the worker has no cross-tenant read.

        Returns:
            int: How many.
        """
        total = 0
        for tenant_id in await self.tenants():
            await _use_tenant(self._connection, tenant_id)
            total += (await self._connection.execute(_OVERDUE)).scalar_one()
        return total

    async def staged_rows(self, tenant_id: UUID, manifest_id: UUID) -> list[Record]:
        """Read a manifest's staged rows: the only read path for raw staging.

        Locks the manifest first and refuses unless it is STAGED and within its
        deadline, so expired rows are unreadable even if pruning is late.

        Args:
            tenant_id (UUID): The tenant.
            manifest_id (UUID): The manifest.

        Returns:
            list[Record]: The records, in order.

        Raises:
            StagingUnavailableError: If the manifest is missing, expired, verified or
                deleted.
        """
        await _use_tenant(self._connection, tenant_id)
        params = {"tenant_id": tenant_id, "id": manifest_id}
        readable = (await self._connection.execute(_LOCK_FOR_READ, params)).scalar()
        if not readable:
            raise StagingUnavailableError
        found = await self._connection.execute(_READ_ROWS, params)
        return [Record(r.record_number, r.line_number, tuple(r.fields)) for r in found]


class PostgresStagingStore:
    """Opens the worker's staging retention and read transactions."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the worker's engine.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
        """
        self._engine = engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresStagingTransaction]:
        """A short, deadline-bounded transaction; commits on success.

        Yields:
            PostgresStagingTransaction: The transaction.
        """
        async with bounded(self._engine) as connection:
            yield PostgresStagingTransaction(connection)
