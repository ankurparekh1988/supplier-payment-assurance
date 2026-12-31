"""PostgreSQL stores for the UK Sanctions List and direct screening, as the worker.

A list load and a screening run each write in one transaction, so a reader sees all
of it or none. They are the two bulk writes here: up to 60 s per statement and 120 s
overall instead of the usual 2 s and 10 s, still with a 2 s lock wait. Each takes a
try-lock first (one for loads, one per tenant for runs); a second load or run at the
same time is refused with nothing written. A run publishes only if no load has been
recorded since it read the list, checked under the load lock held shared, so a run
scored against a replaced list writes nothing. The list tables are shared reference data
with no tenant; screening rows are the tenant's, written under its service context
with the screening permission, since they are SCREENING-class.
"""

import asyncio
import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.sanctions import (
    ActiveList,
    CaseHead,
    ConcurrentWorkError,
    LatestResult,
    LoadOutcome,
    LoadRequest,
    Paid,
    ParsedList,
    PlannedHit,
    RunRecord,
    SupersededRunError,
    key_of,
    plan_hits,
)
from spa.app.screening import CheckState, Reason
from spa.db import context
from spa.db.outbox import bounded
from spa.db.source_scope import require_active
from spa.db.window_state import admit
from spa.domain.sanctions import RULE, Action, Entry, EntryKind, LoadState, Result, decide

BATCH: Final = 2_000
"""Rows per insert statement."""


def _lock_key(*parts: str) -> int:
    digest = hashlib.sha256("\x1f".join(parts).encode("utf-8")).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


_LOAD_LOCK: Final = _lock_key("spa.sanction_load")
_TRY_LOCK = text("SELECT pg_try_advisory_xact_lock(:key)")
# A run holds the load lock shared while it publishes: no load can start meanwhile.
_TRY_SHARED_LOCK = text("SELECT pg_try_advisory_xact_lock_shared(:key)")
_LATEST_SEQUENCE = text("SELECT max(sequence) FROM spa.sanction_load")
_LATEST_LOAD = text(
    "SELECT l.sequence, l.file_sha256, l.outcome, l.list_id, v.generated_on, v.entries "
    "FROM spa.sanction_load l LEFT JOIN spa.sanction_list v ON v.id = l.list_id "
    "ORDER BY l.sequence DESC LIMIT 1"
)
_LAST_VERSION = text(
    "SELECT id, file_sha256, generated_on, entries FROM spa.sanction_list "
    "ORDER BY generated_on DESC, created_at DESC LIMIT 1"
)
_INSERT_LIST = text(
    "INSERT INTO spa.sanction_list (id, file_sha256, generated_on, validation, schema_path, "
    "schema_sha256, entries, names) VALUES (:id, :sha, :generated, :validation, :path, "
    ":schema_sha, :entries, :names)"
)
_INSERT_ENTRIES = text(
    "INSERT INTO spa.sanction_entry (list_id, unique_id, kind, regime, designated_on, names, "
    "registration_numbers, postcodes, birth_months, nationalities) "
    "SELECT :list, r.unique_id, r.kind, r.regime, r.designated_on, r.names, "
    "r.registration_numbers, r.postcodes, r.birth_months, r.nationalities "
    "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r (unique_id text, kind text, "
    "regime text, designated_on date, names text[], registration_numbers text[], "
    "postcodes text[], birth_months text[], nationalities text[])"
)
_INSERT_LOAD = text(
    "INSERT INTO spa.sanction_load (sequence, file_sha256, outcome, reason, list_id, "
    "validation, schema_path, schema_sha256, generated_on) VALUES (:sequence, :sha, :outcome, "
    ":reason, :list, :validation, :path, :schema_sha, :generated)"
)
_ENTRIES = text(
    "SELECT unique_id, kind, regime, designated_on, names, registration_numbers, postcodes, "
    "birth_months, nationalities FROM spa.sanction_entry WHERE list_id = :list "
    'ORDER BY unique_id COLLATE "C"'
)

_INSERT_RUN = text(
    "INSERT INTO spa.screening_run (tenant_id, id, load_sequence, list_id, rule_version, scope, "
    "suppliers, strong, possible, not_screened, no_match, started_at, restricted_class) VALUES "
    "(:t, :id, :sequence, :list, :rule, :scope, :suppliers, :strong, :possible, :not_screened, "
    ":no_match, :started, 'SCREENING')"
)
_INSERT_RESULTS = text(
    "INSERT INTO spa.screening_result (tenant_id, run_id, supplier_id, result, direct_state, "
    "direct_reason, identity_state, identity_reason, related_state, related_reason, hits, "
    "company_number, restricted_class) SELECT :t, :run, r.supplier_id, r.result, "
    "r.direct_state, r.direct_reason, r.identity_state, r.identity_reason, r.related_state, "
    "r.related_reason, r.hits, r.company_number, 'SCREENING' "
    "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r (supplier_id uuid, "
    "result text, direct_state text, direct_reason text, identity_state text, "
    "identity_reason text, related_state text, related_reason text, hits integer, "
    "company_number text)"
)
_HEADS = text(
    "SELECT c.case_key, c.id, c.version, h.evidence_digest, EXISTS (SELECT 1 FROM "
    "spa.screening_hit x WHERE x.tenant_id = c.tenant_id AND x.case_id = c.id "
    "AND x.list_id = :list AND x.evidence_digest = h.evidence_digest) AS listed "
    "FROM spa.screening_case c JOIN spa.screening_hit h "
    "ON h.tenant_id = c.tenant_id AND h.id = c.head_hit_id "
    "WHERE c.tenant_id = :t AND c.case_key = ANY (CAST(:keys AS text[]))"
)
_INSERT_CASES = text(
    "INSERT INTO spa.screening_case (tenant_id, id, case_key, supplier_id, subject_kind, "
    "subject_key, unique_id, status, version, head_hit_id, restricted_class) "
    "SELECT :t, r.id, r.case_key, r.supplier_id, r.subject_kind, r.subject_key, r.unique_id, "
    "'OPEN', 1, r.head, 'SCREENING' FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r "
    "(id uuid, case_key text, supplier_id uuid, subject_kind text, subject_key text, "
    "unique_id text, head uuid)"
)
_INSERT_HITS = text(
    "INSERT INTO spa.screening_hit (tenant_id, id, case_id, run_id, supplier_id, subject_kind, "
    "subject_key, subject_form, list_id, unique_id, matched_form, score, corroboration, agreed, "
    "result, relationship, control_band, source_date, evidence_digest, restricted_class) "
    "SELECT :t, r.id, r.case_id, :run, r.supplier_id, r.subject_kind, r.subject_key, "
    "r.subject_form, :list, r.unique_id, r.matched_form, r.score, r.corroboration, r.agreed, "
    "r.result, r.relationship, r.control_band, r.source_date, r.digest, 'SCREENING' "
    "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r (id uuid, case_id uuid, "
    "supplier_id uuid, subject_kind text, subject_key text, subject_form text, unique_id text, "
    "matched_form text, score numeric, corroboration text[], agreed jsonb, result text, "
    "relationship text, control_band text[], source_date date, digest text)"
)
# A changed head reopens the case; its earlier decision rows (PR 3) are kept.
_MOVE_HEADS = text(
    "UPDATE spa.screening_case c SET head_hit_id = r.head, version = r.version, status = 'OPEN' "
    "FROM jsonb_to_recordset(CAST(:rows AS jsonb)) AS r (id uuid, head uuid, version integer) "
    "WHERE c.tenant_id = :t AND c.id = r.id"
)
_LATEST_RESULTS = text(
    "SELECT DISTINCT ON (r.supplier_id) r.supplier_id, r.direct_reason, u.list_id, "
    "r.related_state, r.related_reason, r.company_number "
    "FROM spa.screening_result r JOIN spa.screening_run u "
    "ON u.tenant_id = r.tenant_id AND u.id = r.run_id WHERE r.tenant_id = :t "
    "ORDER BY r.supplier_id, u.finished_at DESC, u.id"
)
_PAID = text(
    "SELECT count(*) AS payments, coalesce(sum(p.amount), 0) AS total "
    "FROM spa.payment_supplier s JOIN spa.payment p "
    "ON p.tenant_id = s.tenant_id AND p.id = s.payment_id "
    "WHERE s.tenant_id = :t AND s.supplier_id = :s AND p.payment_date >= :since"
)


@dataclass(frozen=True)
class BulkLimits:
    """A bulk transaction's limits, from settings.

    Attributes:
        overall (float): Seconds for the whole transaction.
        statement (float): Seconds per statement.
    """

    overall: float = 120.0
    statement: float = 60.0


_STATEMENT_TIMEOUT = text("SELECT set_config('statement_timeout', :v, true)")


@asynccontextmanager
async def bulk(engine: AsyncEngine, limits: BulkLimits) -> AsyncIterator[AsyncConnection]:
    """A bulk transaction within its limits, with the usual 2 s lock wait.

    Args:
        engine (AsyncEngine): The worker's engine.
        limits (BulkLimits): Overall and per-statement seconds.

    Yields:
        AsyncConnection: Inside the transaction; commits on success.
    """
    async with asyncio.timeout(limits.overall), engine.begin() as connection:
        await connection.execute(_STATEMENT_TIMEOUT, {"v": f"{int(limits.statement * 1000)}ms"})
        await connection.execute(text("SET LOCAL lock_timeout = '2s'"))
        await admit(connection)
        yield connection


async def _try_lock(connection: AsyncConnection, key: int, statement: Any = _TRY_LOCK) -> None:
    if not (await connection.execute(statement, {"key": key})).scalar_one():
        raise ConcurrentWorkError


def _batches(rows: Sequence[dict[str, Any]]) -> list[str]:
    return [json.dumps(list(rows[i : i + BATCH])) for i in range(0, len(rows), BATCH)]


def _entry_row(entry: Entry) -> dict[str, Any]:
    return {
        "unique_id": entry.unique_id, "kind": entry.kind.value, "regime": entry.regime,
        "designated_on": entry.designated_on.isoformat() if entry.designated_on else None,
        "names": list(entry.names), "registration_numbers": list(entry.registration_numbers),
        "postcodes": list(entry.postcodes), "birth_months": list(entry.birth_months),
        "nationalities": list(entry.nationalities),
    }  # fmt: skip


class PostgresSanctionStore:
    """The shared list tables."""

    def __init__(self, engine: AsyncEngine, limits: BulkLimits | None = None) -> None:
        """Keep the worker's engine and the bulk limits.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
            limits (BulkLimits | None): From settings; the defaults when None.
        """
        self._engine = engine
        self._limits = limits or BulkLimits()

    async def record(self, request: LoadRequest) -> LoadOutcome:
        """Record one load under the load lock, as :func:`decide` rules.

        Args:
            request (LoadRequest): The validated (or failed) file.

        Returns:
            LoadOutcome: What happened.

        Raises:
            ConcurrentWorkError: Another load holds the lock; nothing was written.
        """
        async with bulk(self._engine, self._limits) as connection:
            await _try_lock(connection, _LOAD_LOCK)
            latest = (await connection.execute(_LATEST_LOAD)).first()
            version = (await connection.execute(_LAST_VERSION)).first()
            state = LoadState(
                latest.file_sha256 if latest else None,
                bool(latest and latest.outcome == "SUCCEEDED"),
                version.file_sha256 if version else None,
                version.generated_on if version else None,
            )
            action = decide(state, request.sha256, request.generated, request.parsed is not None)
            if action is Action.NOOP and latest is not None:
                return LoadOutcome(
                    action, latest.sequence, latest.list_id, request.generated,
                    entries=latest.entries,
                )  # fmt: skip
            if action is Action.REFUSED_STALE:
                active = latest.list_id if latest and latest.outcome == "SUCCEEDED" else None
                return LoadOutcome(action, None, active, request.generated)
            sequence = (latest.sequence if latest else 0) + 1
            list_id: UUID | None = None
            entries = 0
            if action is Action.REACTIVATED and version is not None:
                list_id, entries = version.id, version.entries
            elif action is Action.ACTIVATED and request.parsed is not None:
                list_id, entries = uuid4(), len(request.parsed.entries)
                await self._insert_version(connection, list_id, request, request.parsed)
            schema = request.schema
            params = {
                "sequence": sequence, "sha": request.sha256,
                "outcome": "SUCCEEDED" if list_id else "FAILED",
                "reason": request.reason.value if request.reason else None,
                "list": list_id, "validation": request.validation.value,
                "path": schema.path if schema else None,
                "schema_sha": schema.sha256 if schema else None, "generated": request.generated,
            }  # fmt: skip
            await connection.execute(_INSERT_LOAD, params)
        return LoadOutcome(action, sequence, list_id, request.generated, request.reason, entries)

    async def _insert_version(
        self, connection: AsyncConnection, list_id: UUID, request: LoadRequest, parsed: ParsedList
    ) -> None:
        schema = request.schema
        params = {
            "id": list_id, "sha": request.sha256, "generated": parsed.generated,
            "validation": request.validation.value, "path": schema.path if schema else None,
            "schema_sha": schema.sha256 if schema else None,
            "entries": len(parsed.entries), "names": parsed.names,
        }  # fmt: skip
        await connection.execute(_INSERT_LIST, params)
        for rows in _batches([_entry_row(e) for e in parsed.entries]):
            await connection.execute(_INSERT_ENTRIES, {"list": list_id, "rows": rows})

    async def active(self) -> ActiveList:
        """Return the active list: the latest attempt's version, if it succeeded.

        Returns:
            ActiveList: The list, or why there is none.
        """
        async with bounded(self._engine) as connection:
            latest = (await connection.execute(_LATEST_LOAD)).first()
        if latest is None:
            return ActiveList(None, None, reason=Reason.NO_ACTIVE_LIST)
        if latest.outcome != "SUCCEEDED":
            return ActiveList(latest.sequence, None, reason=Reason.LIST_INVALID)
        return ActiveList(latest.sequence, latest.list_id, latest.generated_on)

    async def entries(self, list_id: UUID) -> list[Entry]:
        """Return a version's entries.

        Args:
            list_id (UUID): The version.

        Returns:
            list[Entry]: By Unique ID.
        """
        async with bulk(self._engine, self._limits) as connection:
            rows = (await connection.execute(_ENTRIES, {"list": list_id})).all()
        return [
            Entry(
                r.unique_id,
                EntryKind(r.kind),
                r.regime,
                r.designated_on,
                tuple(r.names),
                tuple(r.registration_numbers),
                tuple(r.postcodes),
                tuple(r.birth_months),
                tuple(r.nationalities),
            )
            for r in rows
        ]


def _relationship(hit: Any) -> dict[str, Any]:
    r = hit.relationship
    if r is None:
        return {"relationship": None, "control_band": [], "source_date": None}
    return {
        "relationship": r.role[:200], "control_band": list(r.band),
        "source_date": r.source_date.isoformat() if r.source_date else None,
    }  # fmt: skip


def _result_row(r: Any) -> dict[str, Any]:
    return {
        "supplier_id": str(r.supplier_id), "result": r.result.value,
        "direct_state": r.direct[0].value, "direct_reason": r.direct[1] and r.direct[1].value,
        "identity_state": r.identity[0].value,
        "identity_reason": r.identity[1] and r.identity[1].value,
        "related_state": r.related[0].value,
        "related_reason": r.related[1] and r.related[1].value, "hits": len(r.hits),
        "company_number": r.company_number,
    }  # fmt: skip


async def use_screening(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Select the tenant for service work that reads and writes SCREENING rows.

    Args:
        connection (AsyncConnection): The transaction.
        tenant_id (UUID): The tenant.
    """
    await context.apply(
        connection,
        context.TenantContext(tenant_id, context.AuthMode.SERVICE, perm_screening=True),
    )


class PostgresScreeningStore:
    """The tenant's restricted screening tables."""

    def __init__(self, engine: AsyncEngine, limits: BulkLimits | None = None) -> None:
        """Keep the worker's engine and the bulk limits.

        Args:
            engine (AsyncEngine): Connected as ``spa_worker``.
            limits (BulkLimits | None): From settings; the defaults when None.
        """
        self._engine = engine
        self._limits = limits or BulkLimits()

    async def write_run(self, tenant_id: UUID, record: RunRecord) -> list[PlannedHit]:
        """Write a run, its results, cases and hits in one transaction.

        Args:
            tenant_id (UUID): The tenant.
            record (RunRecord): The run.

        Returns:
            list[PlannedHit]: The hit rows written.

        Raises:
            ConcurrentWorkError: Another run of this tenant, or a load, holds its lock.
            SupersededRunError: A load came after the run read the list; nothing written.
        """
        active = record.active
        async with bulk(self._engine, self._limits) as connection:
            await use_screening(connection, tenant_id)
            await require_active(connection, tenant_id)
            await _try_lock(connection, _lock_key("spa.screening_run", str(tenant_id)))
            await _try_lock(connection, _LOAD_LOCK, _TRY_SHARED_LOCK)
            latest = (await connection.execute(_LATEST_SEQUENCE)).scalar_one()
            if latest != active.sequence:
                raise SupersededRunError
            await connection.execute(
                _INSERT_RUN,
                {
                    "t": tenant_id, "id": record.run_id, "sequence": active.sequence,
                    "list": active.list_id, "rule": RULE, "scope": record.scope,
                    "suppliers": len(record.results), "strong": record.count(Result.STRONG),
                    "possible": record.count(Result.POSSIBLE),
                    "not_screened": record.count(Result.NOT_SCREENED),
                    "no_match": record.count(Result.NO_MATCH), "started": record.started_at,
                },
            )  # fmt: skip
            for rows in _batches([_result_row(r) for r in record.results]):
                await connection.execute(
                    _INSERT_RESULTS, {"t": tenant_id, "run": record.run_id, "rows": rows}
                )
            planned = await self._write_hits(connection, tenant_id, record)
        return planned

    async def _write_hits(
        self, connection: AsyncConnection, tenant_id: UUID, record: RunRecord
    ) -> list[PlannedHit]:
        keys = [key_of(r.supplier_id, h) for r in record.results for h in r.hits]
        if not keys or record.active.list_id is None:
            return []
        params = {"t": tenant_id, "list": record.active.list_id, "keys": keys}
        heads = {
            row.case_key: CaseHead(row.id, row.version, row.evidence_digest, row.listed)
            for row in (await connection.execute(_HEADS, params)).all()
        }
        planned = plan_hits(record, heads)
        cases = [
            {
                "id": str(p.case_id),
                "case_key": key_of(p.supplier_id, p.hit),
                "supplier_id": str(p.supplier_id),
                "subject_kind": p.hit.subject_kind,
                "subject_key": p.hit.subject_key or str(p.supplier_id),
                "unique_id": p.hit.entry.unique_id,
                "head": str(p.hit_id),
            }
            for p in planned
            if p.new_case
        ]
        hits = [
            {
                "id": str(p.hit_id), "case_id": str(p.case_id), "supplier_id": str(p.supplier_id),
                "subject_kind": p.hit.subject_kind,
                "subject_key": p.hit.subject_key or str(p.supplier_id),
                "subject_form": p.hit.subject_form,
                "unique_id": p.hit.entry.unique_id, "matched_form": p.hit.matched_form,
                "score": str(round(Decimal(p.hit.score), 2)),
                "corroboration": [c.value for c in p.hit.corroboration],
                "agreed": [[a.kind.value, a.value] for a in p.hit.agreed],
                "result": p.hit.result.value, "digest": p.hit.digest(),
                **_relationship(p.hit),
            }
            for p in planned
        ]  # fmt: skip
        moves = [
            {"id": str(p.case_id), "head": str(p.hit_id), "version": p.version}
            for p in planned
            if p.moves_head
        ]
        for rows in _batches(cases):
            await connection.execute(_INSERT_CASES, {"t": tenant_id, "rows": rows})
        for rows in _batches(hits):
            await connection.execute(
                _INSERT_HITS,
                {"t": tenant_id, "run": record.run_id, "list": record.active.list_id,
                 "rows": rows},
            )  # fmt: skip
        for rows in _batches(moves):
            await connection.execute(_MOVE_HEADS, {"t": tenant_id, "rows": rows})
        return planned

    async def latest_results(self, tenant_id: UUID) -> dict[UUID, LatestResult]:
        """Return each screened supplier's checks in its latest result.

        Args:
            tenant_id (UUID): The tenant.

        Returns:
            dict[UUID, LatestResult]: Direct reason and list, related state and company.
        """
        async with bounded(self._engine) as connection:
            await use_screening(connection, tenant_id)
            rows = (await connection.execute(_LATEST_RESULTS, {"t": tenant_id})).all()
        return {
            r.supplier_id: LatestResult(
                Reason(r.direct_reason) if r.direct_reason else None, r.list_id,
                CheckState(r.related_state),
                Reason(r.related_reason) if r.related_reason else None, r.company_number,
            )
            for r in rows
        }  # fmt: skip

    async def paid_since(self, tenant_id: UUID, supplier_id: UUID, since: date) -> Paid:
        """Return the supplier's current payments on or after a date.

        Args:
            tenant_id (UUID): The tenant.
            supplier_id (UUID): The supplier.
            since (date): The first day counted.

        Returns:
            Paid: How many, and their sum.
        """
        async with bounded(self._engine) as connection:
            await use_screening(connection, tenant_id)
            params = {"t": tenant_id, "s": supplier_id, "since": since}
            row = (await connection.execute(_PAID, params)).one()
        return Paid(row.payments, Decimal(row.total))
