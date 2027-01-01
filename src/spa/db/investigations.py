"""PostgreSQL investigation rows, in whichever transaction the caller holds.

The same statements serve the request route (``spa_app``, the requester's membership),
the worker's final transaction (``spa_worker``) and an admin's failure (``spa_app``):
row-level security confines each to the selected tenant. Every path that frees or takes
the tenant's slot first takes a transaction-scoped advisory lock on the tenant, before
any investigation or outbox row, so slot changes are serialized in one lock order. The
partial unique index on ``in_flight`` is still what guarantees one in flight, and a
selection that would break it is rolled back to its savepoint and selects nothing.
"""

# SQL here is assembled from module constants only, never from input; values are bound.
# ruff: noqa: S608

from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any, Final
from uuid import UUID, uuid4

from sqlalchemy import Row, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.case_file import CaseFileSteps
from spa.app.investigations import (
    REQUESTED,
    SEVERITY_RANK,
    AgentRunner,
    CasePriority,
    DraftProjection,
    Investigation,
    InvestigationHandlers,
    OpenRuns,
    Publish,
    RequestKey,
    dedup_key,
)
from spa.app.tasks import EffectScope, Handler
from spa.db import context
from spa.db.case_file import PostgresCaseFiles
from spa.db.cases import CURRENT_RULE
from spa.db.outbox import PostgresWorkerStore
from spa.domain.envelope import Envelope
from spa.domain.states import InvestigationState

_COLUMNS: Final = (
    "tenant_id, id, case_id, state, run_no, attempt, in_flight, selected_outbox_id, "
    "reason_code, requester_directory, requester_oid, requested_at"
)
_LOCK_SLOT = text("SELECT pg_advisory_xact_lock(hashtextextended('spa.investigation:' || :t, 0))")
_LOCK = text(
    f"SELECT {_COLUMNS} FROM spa.investigation WHERE tenant_id = :t AND id = :id FOR UPDATE"
)
_SHARE = text(
    f"SELECT {_COLUMNS} FROM spa.investigation WHERE tenant_id = :t AND id = :id FOR SHARE"
)
_BY_CASE = text(f"SELECT {_COLUMNS} FROM spa.investigation WHERE case_id = :c")
# One statement, so the draft and the head it is compared with are one snapshot. A decision
# moves the version; a rebuild moves the build, and pending evidence leaves none current.
_DRAFT = text(
    "WITH e AS (SELECT build_id FROM spa.case_evidence_state()) "
    "SELECT d.assessment, d.claims, d.reasoning, d.missing, d.next_steps, d.limitations, "
    "d.model, d.prompt_version, d.generated_at, d.revision_no, "
    "COALESCE((d.case_version, d.revision_no, d.build_id) = "
    f"(c.version, c.revision_no, (SELECT build_id FROM e)) AND {CURRENT_RULE}, false) "
    "AS current FROM spa.case_file_draft d JOIN spa.review_case c "
    "ON c.tenant_id = d.tenant_id AND c.id = :c "
    "WHERE d.tenant_id = :t AND d.run_id = :r AND d.status = 'PUBLISHED'"
)
_BY_KEY = text(
    "SELECT case_id, investigation_id, run_no FROM spa.investigation_request "
    "WHERE requester_directory = :d AND requester_oid = :o AND request_key = :k"
)
_RECORD_KEY = text(
    "INSERT INTO spa.investigation_request (tenant_id, requester_directory, requester_oid, "
    "request_key, investigation_id, case_id, run_no, restricted_class) SELECT tenant_id, "
    "requester_directory, requester_oid, :k, id, case_id, run_no, restricted_class "
    "FROM spa.investigation WHERE tenant_id = :t AND id = :id"
)
_CASE = text(
    "SELECT rc.restricted_class, cr.severity, cr.exposure FROM spa.review_case rc "
    "JOIN spa.case_revision cr ON cr.tenant_id = rc.tenant_id AND cr.case_id = rc.id "
    "AND cr.revision_no = rc.revision_no WHERE rc.id = :c"
)
_INSERT = text(
    "INSERT INTO spa.investigation (tenant_id, id, case_id, state, run_no, attempt, in_flight, "
    "severity_rank, exposure, requester_directory, requester_oid, requested_by_pseudonym, "
    "restricted_class) VALUES (:t, :id, :c, 'QUEUED', :run_no, 0, false, :rank, "
    ":exposure, :d, :o, :ps, :class)"
)
_REQUEUE = text(
    "UPDATE spa.investigation SET state = 'QUEUED', run_no = :run_no, attempt = 0, "
    "in_flight = false, selected_outbox_id = NULL, reason_code = NULL, severity_rank = :rank, "
    "exposure = :exposure, requester_directory = :d, requester_oid = :o, "
    "requested_by_pseudonym = :ps, requested_at = clock_timestamp(), "
    "updated_at = clock_timestamp(), version = version + 1 WHERE tenant_id = :t AND id = :id"
)
_TASK = text(
    "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, subject_id, actor_kind, "
    "actor_oid, actor_directory_tid) VALUES (:id, :t, :e, :dedup, :subject, 'HUMAN', :o, :d) "
    "RETURNING created_at"
)
_OWN = text(
    "UPDATE spa.investigation SET state = :s, attempt = :a, in_flight = true, "
    "selected_outbox_id = :outbox, updated_at = clock_timestamp(), version = version + 1 "
    "WHERE tenant_id = :t AND id = :id"
)
_FINISH = text(
    "UPDATE spa.investigation SET state = :s, reason_code = :r, in_flight = false, "
    "selected_outbox_id = NULL, updated_at = clock_timestamp(), version = version + 1 "
    "WHERE tenant_id = :t AND id = :id"
)
SLOT_INDEX: Final = "investigation_one_in_flight"
_SLOT_TAKEN = text("SELECT 1 FROM spa.investigation WHERE tenant_id = :t AND in_flight")
# Screening first, then severity, exposure (largest first), oldest; id makes it stable.
_NEXT = text(
    f"SELECT {_COLUMNS} FROM spa.investigation WHERE tenant_id = :t AND state = 'QUEUED' "
    "AND NOT in_flight ORDER BY (restricted_class = 'SCREENING') DESC, severity_rank, "
    "exposure DESC, requested_at, id LIMIT 1 FOR UPDATE"
)


def _row(row: Row[Any]) -> Investigation:
    return Investigation(
        row.tenant_id, row.id, row.case_id, InvestigationState(row.state), row.run_no,
        row.attempt, row.in_flight, row.selected_outbox_id, row.reason_code,
        row.requester_directory, row.requester_oid, row.requested_at,
    )  # fmt: skip


class PostgresInvestigations:
    """:class:`spa.app.investigations.InvestigationRows` on one connection."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Wrap a connection inside a transaction its caller owns.

        Args:
            connection (AsyncConnection): Tenant already selected.
        """
        self._connection = connection

    @classmethod
    def of(cls, scope: EffectScope) -> "PostgresInvestigations":
        """The rows on a worker or recovery transaction's connection.

        Args:
            scope (EffectScope): A transaction exposing ``connection``.

        Returns:
            PostgresInvestigations: Rows on that connection.
        """
        connection = getattr(scope, "connection", None)
        if not isinstance(connection, AsyncConnection):
            raise TypeError("investigation rows need a database transaction")
        return cls(connection)

    async def lock_slot(self, tenant_id: UUID) -> None:
        """Serialize the tenant's slot changes (before any row or outbox lock)."""
        await self._connection.execute(_LOCK_SLOT, {"t": str(tenant_id)})

    async def lock(self, tenant_id: UUID, investigation_id: UUID) -> Investigation | None:
        """The investigation, locked."""
        found = await self._connection.execute(_LOCK, {"t": tenant_id, "id": investigation_id})
        row = found.one_or_none()
        return _row(row) if row is not None else None

    async def share(self, tenant_id: UUID, investigation_id: UUID) -> Investigation | None:
        """The investigation, share-locked: a reader's lock that the worker's waits for."""
        found = await self._connection.execute(_SHARE, {"t": tenant_id, "id": investigation_id})
        row = found.one_or_none()
        return _row(row) if row is not None else None

    async def by_case(self, case_id: UUID) -> Investigation | None:
        """The case's investigation."""
        row = (await self._connection.execute(_BY_CASE, {"c": case_id})).one_or_none()
        return _row(row) if row is not None else None

    async def published_draft(self, row: Investigation, rid: UUID) -> DraftProjection | None:
        """The run's published draft, with whether the case is still as it was drafted.

        The table's policies return a published draft of a case the caller can see; the
        service decides who in the tenant may read it.

        Args:
            row (Investigation): The case's investigation.
            rid (UUID): Its current run, derived from that row.

        Returns:
            DraftProjection | None: The draft, or None if this person may not read one.
        """
        params = {"t": row.tenant_id, "c": row.case_id, "r": rid}
        found = (await self._connection.execute(_DRAFT, params)).one_or_none()
        return DraftProjection(**found._mapping) if found is not None else None

    async def by_key(self, directory: UUID, oid: UUID, key: UUID) -> RequestKey | None:
        """What this person's key requested in the selected tenant."""
        params = {"d": directory, "o": oid, "k": key}
        row = (await self._connection.execute(_BY_KEY, params)).one_or_none()
        return RequestKey(row.case_id, row.investigation_id, row.run_no) if row else None

    async def record_key(self, row: Investigation, key: UUID) -> None:
        """Keep an accepted key, with the class and run copied from the row itself."""
        await self._connection.execute(_RECORD_KEY, {"k": key, "t": row.tenant_id, "id": row.id})

    async def case_priority(self, case_id: UUID) -> CasePriority | None:
        """The visible case's class and its head revision's severity and exposure."""
        row = (await self._connection.execute(_CASE, {"c": case_id})).one_or_none()
        return CasePriority(row[0], row[1], row[2]) if row is not None else None

    async def insert(self, row: Investigation, priority: CasePriority, pseudonym: str) -> None:
        """Insert a new QUEUED investigation."""
        await self._connection.execute(_INSERT, _request_params(row, priority, pseudonym))

    async def requeue(self, row: Investigation, priority: CasePriority, pseudonym: str) -> None:
        """Queue a finished investigation as its next run."""
        await self._connection.execute(_REQUEUE, _request_params(row, priority, pseudonym))

    async def task(self, event_type: str, row: Investigation) -> Envelope:
        """Insert the outbox row for this run attempt, acting for the requester."""
        outbox_id = uuid4()
        key = dedup_key(event_type, row)
        params = {
            "id": outbox_id, "t": row.tenant_id, "e": event_type, "dedup": key, "subject": row.id,
            "o": row.requester_oid, "d": row.requester_directory,
        }  # fmt: skip
        created_at = (await self._connection.execute(_TASK, params)).scalar_one()
        return Envelope(outbox_id, row.tenant_id, event_type, key, created_at, 0)

    async def own(self, row: Investigation, state: InvestigationState, outbox_id: UUID) -> None:
        """Keep the slot, at ``row``'s attempt, owned by ``outbox_id`` from now on."""
        params = {"s": state.value, "a": row.attempt, "outbox": outbox_id}
        await self._connection.execute(_OWN, {**params, "t": row.tenant_id, "id": row.id})

    async def finish(
        self, row: Investigation, state: InvestigationState, reason: str | None
    ) -> None:
        """Record a terminal outcome and free the slot."""
        params = {"s": state.value, "r": reason, "t": row.tenant_id, "id": row.id}
        await self._connection.execute(_FINISH, params)

    async def select_next(self, tenant_id: UUID) -> Envelope | None:
        """Give a free slot to the next waiting investigation, with its first event."""
        if await self._connection.scalar(_SLOT_TAKEN, {"t": tenant_id}) is not None:
            return None
        found = (await self._connection.execute(_NEXT, {"t": tenant_id})).one_or_none()
        if found is None:
            return None
        chosen = _row(found)
        try:
            async with self._connection.begin_nested():
                event = await self.task(REQUESTED, chosen)
                await self.own(chosen, InvestigationState.QUEUED, event.outbox_id)
        except IntegrityError as exc:
            if not _slot_taken(exc):
                raise  # anything else rolls the whole transaction back
            return None  # a concurrent selection took the slot first
        return event


def _slot_taken(exc: IntegrityError) -> bool:
    """Whether this is the one-in-flight index refusing a second selection."""
    orig = exc.orig
    named = getattr(getattr(orig, "__cause__", None), "constraint_name", None)
    return getattr(orig, "sqlstate", None) == "23505" and named == SLOT_INDEX


def _request_params(row: Investigation, priority: CasePriority, pseudonym: str) -> dict[str, Any]:
    return {
        "t": row.tenant_id, "id": row.id, "c": row.case_id, "run_no": row.run_no,
        "rank": SEVERITY_RANK[priority.severity], "exposure": priority.exposure,
        "d": row.requester_directory, "o": row.requester_oid, "ps": pseudonym,
        "class": priority.restricted_class,
    }  # fmt: skip


def worker_reads(
    store: PostgresWorkerStore,
) -> Callable[[UUID], AbstractAsyncContextManager[PostgresInvestigations]]:
    """``prepare``'s short read: a worker transaction in the task's tenant.

    Args:
        store (PostgresWorkerStore): The worker's store.

    Returns:
        Callable[[UUID], AbstractAsyncContextManager[PostgresInvestigations]]: The opener.
    """

    @asynccontextmanager
    async def read(tenant_id: UUID) -> AsyncIterator[PostgresInvestigations]:
        async with store.transaction() as tx:
            await context.apply(
                tx.connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE)
            )
            yield PostgresInvestigations(tx.connection)

    return read


def investigation_handlers(
    store: PostgresWorkerStore | None = None,
    open_runs: OpenRuns | None = None,
    publish: Publish | None = None,
    *,
    runner: AgentRunner | None = None,
) -> dict[str, Handler]:
    """Both investigation handlers on PostgreSQL.

    Args:
        store (PostgresWorkerStore | None): The worker's store, for ``prepare``'s read;
            None for admin recovery, which runs only the lock and DEAD callbacks.
        open_runs (OpenRuns | None): The ledger's runs; None without ledger settings.
        publish (Publish | None): The post-commit fast path, if a queue is configured.
        runner (AgentRunner | None): The agent for started runs; None is the fake close.

    Returns:
        dict[str, Handler]: Handlers by event type.
    """
    reads = worker_reads(store) if store is not None else None
    publisher = CaseFileSteps(PostgresInvestigations.of, PostgresCaseFiles.of)
    return InvestigationHandlers(
        PostgresInvestigations.of, reads, open_runs, publish, runner, publisher
    ).handlers()
