"""PostgreSQL outbox stores for the worker, the dispatcher, retention and recovery.

Each store opens short transactions with a 2 s statement and lock timeout and a 10 s
overall deadline; none is held across a queue or outside call. Every lease write is a
single compare-and-set on owner, generation, replay generation and a live lease
(``lease_until > clock_timestamp()``; at or past it, the lease may be taken over).
Times come from the database clock.

Lock order is the R19 order: membership (``auth.lock_my_membership()``), then the
handler's business rows, then the outbox row. A poison obligation is locked only after
its outbox row (failure, replay, poison marking and retention alike). The claims are
single-row, single-statement transactions, so they hold no other lock while waiting.
"""

# SQL here is assembled from module constants only, never from input; values are bound.
# ruff: noqa: S608

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from typing import Any, Final
from uuid import UUID

from sqlalchemy import Row, text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.app.authz import HumanIdentity
from spa.app.dispatch import Alerts, Candidate, Obligation, ObligationCursor
from spa.app.ops import OutboxMissingError, OutboxMovedError, Recovered
from spa.app.retention import Pruned
from spa.app.tasks import (
    MAX_FAILURES,
    Grant,
    HumanActor,
    LoadedRow,
    ServiceActor,
    Task,
    TaskActor,
)
from spa.db import context
from spa.db.window_state import admit
from spa.domain.envelope import Envelope

DEADLINE: Final = timedelta(seconds=10)
SYSTEM_ACTOR: Final = "system:outbox"
RECOVERY_ACTOR: Final = "outbox_recovery"

_LIVE = "o.status IN ('PENDING', 'PUBLISHED')"
_NOT_PROCESSED = (
    "NOT EXISTS (SELECT 1 FROM spa.processed_event p "
    "WHERE p.tenant_id = o.tenant_id AND p.dedup_key = o.dedup_key)"
)
_NO_LIVE_LEASE = "(o.lease_until IS NULL OR o.lease_until <= clock_timestamp())"
_ROW = "o.tenant_id = :tenant_id AND o.id = :id AND o.replay_count = :replay_count"
_HELD = (
    f"{_ROW} AND o.lease_owner = :owner AND o.lease_gen = :gen AND {_LIVE} "
    f"AND o.lease_until > clock_timestamp() AND {_NOT_PROCESSED}"
)
_TTL = "make_interval(secs => :ttl)"

_LOAD = text(
    "SELECT o.id, o.tenant_id, o.event_type, o.dedup_key, o.created_at, o.replay_count, "
    "o.subject_id, o.actor_kind, o.actor_oid, o.actor_directory_tid, o.actor_service, "
    f"o.status, o.failure_count, NOT {_NOT_PROCESSED} AS processed, "
    "CASE WHEN o.lease_until > clock_timestamp() THEN o.lease_until - clock_timestamp() END "
    "FROM spa.outbox AS o WHERE o.tenant_id = :tenant_id AND o.id = :id"
)
_ACQUIRE = text(
    f"UPDATE spa.outbox AS o SET lease_owner = :owner, lease_gen = o.lease_gen + 1, "
    f"lease_until = clock_timestamp() + {_TTL} "
    f"WHERE {_ROW} AND {_LIVE} AND {_NO_LIVE_LEASE} AND o.failure_count < {MAX_FAILURES} "
    f"AND {_NOT_PROCESSED} RETURNING o.lease_gen"
)
_RENEW = text(
    f"UPDATE spa.outbox AS o SET lease_until = clock_timestamp() + {_TTL} WHERE {_HELD} RETURNING 1"
)
_FENCE = text(f"SELECT 1 FROM spa.outbox AS o WHERE {_HELD} FOR UPDATE OF o")
_PROCESSED = text(
    "INSERT INTO spa.processed_event (tenant_id, dedup_key, outbox_id) "
    "VALUES (:tenant_id, :dedup_key, :id)"
)
_DONE = text(
    "UPDATE spa.outbox SET status = 'DONE', outcome = :outcome, terminal_at = clock_timestamp(), "
    "lease_owner = NULL, lease_until = NULL WHERE tenant_id = :tenant_id AND id = :id"
)
_DEAD_IF_LIMIT = (
    f"status = CASE WHEN o.failure_count + 1 >= {MAX_FAILURES} THEN 'DEAD' ELSE o.status END, "
    f"terminal_at = CASE WHEN o.failure_count + 1 >= {MAX_FAILURES} "
    "THEN clock_timestamp() END, "
)
_FAILURE = text(
    f"UPDATE spa.outbox AS o SET failure_count = o.failure_count + 1, {_DEAD_IF_LIMIT}"
    f"lease_owner = NULL, lease_until = NULL WHERE {_HELD} RETURNING o.failure_count, o.status"
)
_COMPLETE_DEAD = text(
    "UPDATE spa.outbox AS o SET status = 'DEAD', terminal_at = clock_timestamp(), "
    f"lease_owner = NULL, lease_until = NULL WHERE {_ROW} AND {_LIVE} AND {_NO_LIVE_LEASE} "
    f"AND o.failure_count >= {MAX_FAILURES} AND {_NOT_PROCESSED} RETURNING 1"
)
# One logical obligation per generation, however often the insert is retried.
_OBLIGATION = text(
    "INSERT INTO spa.poison_obligation (outbox_id, replay_count, tenant_id) "
    "VALUES (:id, :replay_count, :tenant_id) ON CONFLICT DO NOTHING"
)
_AUDIT = text(
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, reason, before_state, after_state) VALUES (:tenant_id, :kind, :actor, "
    ":action, 'outbox', :id, :outcome, :reason, :before, :after)"
)


def _row_params(task: Task) -> dict[str, Any]:
    envelope = task.envelope
    return {
        "tenant_id": envelope.tenant_id,
        "id": envelope.outbox_id,
        "replay_count": envelope.replay_count,
    }


def _held_params(task: Task, grant: Grant) -> dict[str, Any]:
    return {**_row_params(task), "owner": grant.owner, "gen": grant.gen}


def _envelope(row: Row[Any]) -> Envelope:
    return Envelope(
        outbox_id=row.id,
        tenant_id=row.tenant_id,
        event_type=row.event_type,
        dedup_key=row.dedup_key,
        created_at=row.created_at,
        replay_count=row.replay_count,
    )


def _actor(row: Row[Any]) -> TaskActor:
    if row.actor_kind == "HUMAN":
        return HumanActor(row.actor_oid, row.actor_directory_tid)
    return ServiceActor(row.actor_service)


@asynccontextmanager
async def bounded(engine: AsyncEngine) -> AsyncIterator[AsyncConnection]:
    """A short transaction: 2 s per statement and lock wait, 10 s overall.

    Args:
        engine (AsyncEngine): The identity's engine.

    Yields:
        AsyncConnection: Inside the transaction; commits on success.
    """
    async with asyncio.timeout(DEADLINE.total_seconds()), engine.begin() as connection:
        await connection.execute(text("SET LOCAL statement_timeout = '2s'"))
        await connection.execute(text("SET LOCAL lock_timeout = '2s'"))
        await admit(connection)
        yield connection


class PostgresWorkerTransaction:
    """One worker transaction. Also the handler's effect scope: ``connection``."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Wrap a connection inside a transaction the store owns.

        Args:
            connection (AsyncConnection): The connection; handlers write through it.
        """
        self.connection = connection

    async def use_service_context(self, tenant_id: UUID) -> None:
        """Select the tenant for service work.

        Args:
            tenant_id (UUID): The task's tenant.
        """
        await context.apply(
            self.connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE)
        )

    async def load(self, tenant_id: UUID, outbox_id: UUID) -> LoadedRow | None:
        """Read the row under the envelope's tenant; other tenants' rows are invisible.

        Args:
            tenant_id (UUID): From the verified envelope.
            outbox_id (UUID): From the verified envelope.

        Returns:
            LoadedRow | None: The row, or None.
        """
        await self.use_service_context(tenant_id)
        row = (
            await self.connection.execute(_LOAD, {"tenant_id": tenant_id, "id": outbox_id})
        ).one_or_none()
        if row is None:
            return None
        task = Task(_envelope(row), row.subject_id, _actor(row))
        return LoadedRow(task, row.status, row.failure_count, row.processed, row[-1])

    async def acquire(self, task: Task, owner: str, ttl: timedelta) -> int | None:
        """Take the lease with a new generation, if eligible.

        Args:
            task (Task): The loaded task.
            owner (str): This acquisition's unique owner.
            ttl (timedelta): Lease length.

        Returns:
            int | None: The new generation, or None.
        """
        await self.use_service_context(task.envelope.tenant_id)
        params = {**_row_params(task), "owner": owner, "ttl": ttl.total_seconds()}
        gen: int | None = await self.connection.scalar(_ACQUIRE, params)
        return gen

    async def renew(self, task: Task, grant: Grant, ttl: timedelta) -> bool:
        """Extend the lease if still held.

        Args:
            task (Task): The task.
            grant (Grant): Owner and generation.
            ttl (timedelta): Lease length from now.

        Returns:
            bool: Whether it was renewed.
        """
        await self.use_service_context(task.envelope.tenant_id)
        params = {**_held_params(task, grant), "ttl": ttl.total_seconds()}
        return await self.connection.scalar(_RENEW, params) is not None

    async def lock_actor(self, task: Task) -> frozenset[str]:
        """Lock the human actor's live memberships in the task's tenant.

        The match is on oid **and** directory, through the R19 lock function; the same
        oid in another directory finds nothing.

        Args:
            task (Task): A task with a human actor.

        Returns:
            frozenset[str]: Their live roles, as locked; empty if none.
        """
        actor = task.actor
        if not isinstance(actor, HumanActor):
            raise TypeError("lock_actor needs a human actor")
        subject = context.IdentityContext(subject_oid=actor.oid, directory_tid=actor.tid)
        await context.apply(
            self.connection,
            context.TenantContext(
                task.envelope.tenant_id, context.AuthMode.MEMBER, subject=subject
            ),
        )
        result = await self.connection.execute(text("SELECT role FROM auth.lock_my_membership()"))
        return frozenset(role for (role,) in result.all())

    async def fence(self, task: Task, grant: Grant) -> bool:
        """Lock the outbox row if this worker still holds a live lease.

        Args:
            task (Task): The task.
            grant (Grant): Owner and generation.

        Returns:
            bool: Whether the fence holds; the row stays locked until commit.
        """
        return await self.connection.scalar(_FENCE, _held_params(task, grant)) is not None

    async def finish(self, task: Task, refusal: str | None) -> None:
        """Record ``processed_event`` and mark DONE; call only after a fence.

        Args:
            task (Task): The task.
            refusal (str | None): The safe-terminal outcome, or None for success.
        """
        params = {**_row_params(task), "dedup_key": task.envelope.dedup_key}
        await self.connection.execute(_PROCESSED, params)
        await self.connection.execute(_DONE, {**_row_params(task), "outcome": refusal})

    async def record_failure(self, task: Task, grant: Grant) -> int | None:
        """Count a failure under the fence; at the limit, DEAD and its obligation.

        Args:
            task (Task): The task.
            grant (Grant): Owner and generation.

        Returns:
            int | None: The new count, or None if the fence failed.
        """
        await self.use_service_context(task.envelope.tenant_id)
        row = (await self.connection.execute(_FAILURE, _held_params(task, grant))).one_or_none()
        if row is None:
            return None
        if row.status == "DEAD":
            await self.connection.execute(_OBLIGATION, _row_params(task))
        count: int = row.failure_count
        return count

    async def complete_dead(self, task: Task) -> bool:
        """Finish a DEAD transition for a row already at the failure limit.

        Args:
            task (Task): The task.

        Returns:
            bool: Whether this call made it DEAD.
        """
        if await self.connection.scalar(_COMPLETE_DEAD, _row_params(task)) is None:
            return False
        await self.connection.execute(_OBLIGATION, _row_params(task))
        return True

    async def audit(
        self,
        task: Task,
        action: str,
        outcome: str,
        reason: str | None,
        before: str | None = None,
        after: str | None = None,
    ) -> None:
        """Append a SYSTEM audit row in the task's (authoritative) tenant.

        Args:
            task (Task): The task, as loaded.
            action (str): What happened.
            outcome (str): SUCCEEDED, REFUSED or FAILED.
            reason (str | None): A fixed reason code.
            before (str | None): Status before, if it changed.
            after (str | None): Status after, if it changed.
        """
        await self.connection.execute(
            _AUDIT,
            {
                "tenant_id": task.envelope.tenant_id,
                "kind": "SYSTEM",
                "actor": SYSTEM_ACTOR,
                "action": action,
                "id": task.envelope.outbox_id,
                "outcome": outcome,
                "reason": reason,
                "before": before,
                "after": after,
            },
        )


class PostgresWorkerStore:
    """Worker transactions on the ``spa_worker`` engine."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the engine.

        Args:
            engine (AsyncEngine): The ``spa_worker`` engine.
        """
        self._engine = engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresWorkerTransaction]:
        """A short worker transaction.

        Yields:
            PostgresWorkerTransaction: Its operations.
        """
        async with bounded(self._engine) as connection:
            yield PostgresWorkerTransaction(connection)


# Due from the later of the last confirmed publication (or creation) and the last attempt,
# so an attempted row waits its turn behind rows not yet tried. greatest() skips NULL.
_DUE = "greatest(coalesce(o.last_published_at, o.created_at), o.publish_attempted_at)"
_RETRY = "interval '11 minutes'"
_CANDIDATES = (
    "SELECT o.id, o.tenant_id, o.event_type, o.dedup_key, o.created_at, o.replay_count, "
    f"o.publish_count, o.last_published_at, o.publish_attempted_at, {_DUE} AS due "
    f"FROM spa.outbox AS o WHERE {_LIVE} AND {_NO_LIVE_LEASE} "
    f"AND {_DUE} <= clock_timestamp() - {_RETRY} AND {_NOT_PROCESSED} "
)
_CANDIDATES_FIRST = text(_CANDIDATES + f"ORDER BY {_DUE}, o.id LIMIT :limit")
_CANDIDATES_AFTER = text(
    _CANDIDATES + f"AND ({_DUE}, o.id) > (:after_due, :after_id) ORDER BY {_DUE}, o.id LIMIT :limit"
)
_SNAPSHOT = (
    "o.publish_count = :publish_count "
    "AND o.last_published_at IS NOT DISTINCT FROM CAST(:last_published_at AS timestamptz) "
)
# Just before the send: still eligible, still exactly as read. Records the attempt.
_CLAIM = text(
    f"UPDATE spa.outbox AS o SET publish_attempted_at = clock_timestamp() WHERE {_ROW} "
    f"AND {_LIVE} AND {_SNAPSHOT}"
    "AND o.publish_attempted_at IS NOT DISTINCT FROM CAST(:attempted_at AS timestamptz) "
    f"AND {_NO_LIVE_LEASE} AND {_NOT_PROCESSED} RETURNING 1"
)
_MARK_PUBLISHED = text(
    "UPDATE spa.outbox AS o SET status = 'PUBLISHED', publish_count = o.publish_count + 1, "
    f"last_published_at = clock_timestamp() WHERE {_ROW} AND {_LIVE} AND {_SNAPSHOT}"
    f"AND {_NO_LIVE_LEASE} AND {_NOT_PROCESSED} RETURNING 1"
)
_OB_DUE = "coalesce(ob.attempted_at, ob.created_at)"
_OBLIGATIONS = (
    "SELECT o.id, o.tenant_id, o.event_type, o.dedup_key, o.created_at, ob.replay_count, "
    f"ob.attempted_at, {_OB_DUE} AS due "
    "FROM spa.poison_obligation AS ob JOIN spa.outbox AS o "
    "ON o.tenant_id = ob.tenant_id AND o.id = ob.outbox_id WHERE ob.published_at IS NULL "
    f"AND (ob.attempted_at IS NULL OR ob.attempted_at <= clock_timestamp() - {_RETRY}) "
)
_OB_ORDER = f"ORDER BY {_OB_DUE}, ob.outbox_id, ob.replay_count LIMIT :limit"
_OBLIGATIONS_FIRST = text(_OBLIGATIONS + _OB_ORDER)
_OBLIGATIONS_AFTER = text(
    _OBLIGATIONS
    + f"AND ({_OB_DUE}, ob.outbox_id, ob.replay_count) > (:after_due, :after_id, :after_gen) "
    + _OB_ORDER
)
_OB_KEY = "tenant_id = :tenant_id AND outbox_id = :id AND replay_count = :replay_count"
_CLAIM_OBLIGATION = text(
    f"UPDATE spa.poison_obligation SET attempted_at = clock_timestamp() WHERE {_OB_KEY} "
    "AND published_at IS NULL "
    "AND attempted_at IS NOT DISTINCT FROM CAST(:attempted_at AS timestamptz) RETURNING 1"
)
# The parent first, as every other path that touches both locks them.
_LOCK_PARENT = text(
    "SELECT 1 FROM spa.outbox AS o WHERE o.tenant_id = :tenant_id AND o.id = :id FOR UPDATE OF o"
)
_MARK_OBLIGATION = text(
    "UPDATE spa.poison_obligation SET published_at = clock_timestamp() "
    f"WHERE {_OB_KEY} AND published_at IS NULL RETURNING 1"
)
# Only the generation the obligation is for; a replayed row is left alone.
_POISONED = text(
    f"UPDATE spa.outbox AS o SET status = 'POISONED' WHERE {_ROW} AND o.status = 'DEAD'"
)
_ALERTS = text(
    "SELECT count(*) FILTER (WHERE o.publish_count > 3), "
    "count(*) FILTER (WHERE o.created_at < clock_timestamp() - interval '45 minutes') "
    f"FROM spa.outbox AS o WHERE {_LIVE}"
)


def _candidate(row: Row[Any]) -> Candidate:
    return Candidate(
        _envelope(row), row.publish_count, row.last_published_at, row.publish_attempted_at, row.due
    )


def _snapshot(candidate: Candidate) -> dict[str, Any]:
    envelope = candidate.envelope
    return {
        "tenant_id": envelope.tenant_id,
        "id": envelope.outbox_id,
        "replay_count": envelope.replay_count,
        "publish_count": candidate.publish_count,
        "last_published_at": candidate.last_published_at,
    }


def _obligation_key(obligation: Obligation) -> dict[str, Any]:
    envelope = obligation.envelope
    return {
        "tenant_id": envelope.tenant_id,
        "id": envelope.outbox_id,
        "replay_count": envelope.replay_count,
    }


class PostgresDispatchTransaction:
    """Dispatcher operations: outbox metadata across tenants, nothing else."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Wrap a connection.

        Args:
            connection (AsyncConnection): Inside the store's transaction.
        """
        self._connection = connection

    async def candidates(self, after: tuple[datetime, UUID] | None, limit: int) -> list[Candidate]:
        """Due rows, oldest first, after the cursor.

        Args:
            after (tuple[datetime, UUID] | None): The last candidate already seen.
            limit (int): Page size.

        Returns:
            list[Candidate]: The page.
        """
        if after is None:
            result = await self._connection.execute(_CANDIDATES_FIRST, {"limit": limit})
        else:
            params = {"limit": limit, "after_due": after[0], "after_id": after[1]}
            result = await self._connection.execute(_CANDIDATES_AFTER, params)
        return [_candidate(row) for row in result.all()]

    async def claim(self, candidate: Candidate) -> bool:
        """Record an attempt if the row is still eligible and exactly as read.

        Args:
            candidate (Candidate): The candidate as read.

        Returns:
            bool: Whether it may be sent now.
        """
        params = {**_snapshot(candidate), "attempted_at": candidate.attempted_at}
        return await self._connection.scalar(_CLAIM, params) is not None

    async def mark_published(self, candidate: Candidate) -> bool:
        """Record a confirmed publication if nothing moved since the snapshot.

        Args:
            candidate (Candidate): The candidate as read.

        Returns:
            bool: Whether it was recorded.
        """
        return await self._connection.scalar(_MARK_PUBLISHED, _snapshot(candidate)) is not None

    async def obligations(self, after: ObligationCursor | None, limit: int) -> list[Obligation]:
        """Unpublished obligations due for an attempt, each with its own generation.

        Args:
            after (ObligationCursor | None): The last obligation already seen.
            limit (int): Page size.

        Returns:
            list[Obligation]: Oldest first.
        """
        if after is None:
            result = await self._connection.execute(_OBLIGATIONS_FIRST, {"limit": limit})
        else:
            params = {
                "limit": limit,
                "after_due": after[0],
                "after_id": after[1],
                "after_gen": after[2],
            }
            result = await self._connection.execute(_OBLIGATIONS_AFTER, params)
        return [Obligation(_envelope(row), row.attempted_at, row.due) for row in result.all()]

    async def claim_obligation(self, obligation: Obligation) -> bool:
        """Record an attempt if the obligation is still unpublished and as read.

        Args:
            obligation (Obligation): The obligation as read.

        Returns:
            bool: Whether it may be sent now.
        """
        params = {**_obligation_key(obligation), "attempted_at": obligation.attempted_at}
        return await self._connection.scalar(_CLAIM_OBLIGATION, params) is not None

    async def mark_poisoned(self, obligation: Obligation) -> bool:
        """Mark it published, and DEAD → POISONED if the row is still that generation.

        Args:
            obligation (Obligation): A sent obligation.

        Returns:
            bool: Whether this call marked it.
        """
        params = _obligation_key(obligation)
        await self._connection.execute(_LOCK_PARENT, params)
        if await self._connection.scalar(_MARK_OBLIGATION, params) is None:
            return False
        await self._connection.execute(_POISONED, params)
        return True

    async def alerts(self) -> Alerts:
        """Counts for the alert lines.

        Returns:
            Alerts: The counts.
        """
        row = (await self._connection.execute(_ALERTS)).one()
        return Alerts(republished=row[0], overdue=row[1])


class PostgresDispatchStore:
    """Dispatcher transactions on the ``spa_dispatcher`` engine."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the engine.

        Args:
            engine (AsyncEngine): The ``spa_dispatcher`` engine.
        """
        self._engine = engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresDispatchTransaction]:
        """A short dispatcher transaction.

        Yields:
            PostgresDispatchTransaction: Its operations.
        """
        async with bounded(self._engine) as connection:
            yield PostgresDispatchTransaction(connection)


_PUBLISHED_OLD = "ob.published_at <= clock_timestamp() - interval '30 days'"
# Parents first (skipping any a replay, failure or marker holds), then their obligations.
_PRUNE_OBLIGATIONS = text(
    "WITH parent AS (SELECT o.tenant_id, o.id FROM spa.outbox AS o WHERE EXISTS "
    "(SELECT 1 FROM spa.poison_obligation AS ob WHERE ob.tenant_id = o.tenant_id "
    f"AND ob.outbox_id = o.id AND {_PUBLISHED_OLD}) "
    "ORDER BY o.id LIMIT :batch FOR UPDATE OF o SKIP LOCKED) "
    "DELETE FROM spa.poison_obligation AS ob USING parent "
    f"WHERE ob.tenant_id = parent.tenant_id AND ob.outbox_id = parent.id AND {_PUBLISHED_OLD}"
)
# Terminal for 45 days and no obligation left; locked so a concurrent replay waits or wins.
_PRUNE_ROWS = text(
    "SELECT o.id FROM spa.outbox AS o WHERE o.status IN ('DONE', 'DEAD', 'POISONED') "
    "AND o.terminal_at <= clock_timestamp() - interval '45 days' "
    "AND NOT EXISTS (SELECT 1 FROM spa.poison_obligation AS ob "
    "WHERE ob.tenant_id = o.tenant_id AND ob.outbox_id = o.id) "
    "ORDER BY o.terminal_at, o.id LIMIT :batch FOR UPDATE OF o SKIP LOCKED"
)
_PRUNE_PROCESSED = text(
    "DELETE FROM spa.processed_event WHERE tenant_id = :tenant_id AND outbox_id = ANY(:ids)"
)
_PRUNE_OUTBOX = text("DELETE FROM spa.outbox WHERE tenant_id = :tenant_id AND id = ANY(:ids)")


class PostgresPruneTransaction:
    """Retention operations on the worker identity."""

    def __init__(self, connection: AsyncConnection) -> None:
        """Wrap a connection.

        Args:
            connection (AsyncConnection): Inside the store's transaction.
        """
        self._connection = connection

    async def tenants(self) -> list[UUID]:
        """Every tenant.

        Returns:
            list[UUID]: Tenant ids.
        """
        result = await self._connection.execute(text("SELECT id FROM spa.tenant ORDER BY id"))
        return [tenant_id for (tenant_id,) in result.all()]

    async def prune_tenant(self, tenant_id: UUID, batch: int) -> Pruned:
        """Prune one tenant: published obligations first, then eligible rows.

        Args:
            tenant_id (UUID): The tenant; row-level security keeps every statement in it.
            batch (int): Most rows of each kind.

        Returns:
            Pruned: What was removed.
        """
        await context.apply(
            self._connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE)
        )
        obligations = await self._connection.execute(_PRUNE_OBLIGATIONS, {"batch": batch})
        result = await self._connection.execute(_PRUNE_ROWS, {"batch": batch})
        ids = [row_id for (row_id,) in result.all()]
        if ids:
            params = {"tenant_id": tenant_id, "ids": ids}
            await self._connection.execute(_PRUNE_PROCESSED, params)
            await self._connection.execute(_PRUNE_OUTBOX, params)
        return Pruned(obligations=obligations.rowcount, rows=len(ids))


class PostgresPruneStore:
    """Retention transactions on the ``spa_worker`` engine."""

    def __init__(self, engine: AsyncEngine) -> None:
        """Keep the engine.

        Args:
            engine (AsyncEngine): The ``spa_worker`` engine.
        """
        self._engine = engine

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresPruneTransaction]:
        """A short retention transaction.

        Yields:
            PostgresPruneTransaction: Its operations.
        """
        async with bounded(self._engine) as connection:
            yield PostgresPruneTransaction(connection)


# Unlocked: these fields never change for a row, so they can pick the locks to take first.
_RECOVER_PEEK = text(
    "SELECT o.id, o.tenant_id, o.event_type, o.dedup_key, o.created_at, o.replay_count, "
    "o.subject_id FROM spa.outbox AS o WHERE o.id = :id"
)
_RECOVER_LOCK = text("SELECT o.status FROM spa.outbox AS o WHERE o.id = :id FOR UPDATE OF o")
_RECOVER_NOT_PROCESSED = (
    "NOT EXISTS (SELECT 1 FROM spa.processed_event p "
    "WHERE p.tenant_id = o.tenant_id AND p.outbox_id = o.id)"
)
_RECOVERED = (
    "RETURNING o.id, o.tenant_id, o.event_type, o.dedup_key, o.created_at, o.replay_count, "
    "o.failure_count, o.lease_gen, o.status"
)
_REPLAY = text(
    "UPDATE spa.outbox AS o SET status = 'PENDING', failure_count = 0, "
    "replay_count = o.replay_count + 1, replayed_by = :oid, replayed_by_tid = :tid, "
    "lease_owner = NULL, lease_until = NULL, publish_count = 0, last_published_at = NULL, "
    "publish_attempted_at = NULL, terminal_at = NULL "
    "WHERE o.id = :id AND o.replay_count = :expected "
    f"AND o.status IN ('DEAD', 'POISONED') AND {_NO_LIVE_LEASE} AND {_RECOVER_NOT_PROCESSED} "
    + _RECOVERED
)
_FAIL = text(
    f"UPDATE spa.outbox AS o SET failure_count = o.failure_count + 1, {_DEAD_IF_LIMIT}"
    "lease_owner = NULL, lease_until = NULL WHERE o.id = :id AND o.replay_count = :expected "
    "AND o.failure_count = :expected_failures AND o.lease_gen = :expected_gen "
    f"AND {_LIVE} AND {_NO_LIVE_LEASE} "
    f"AND {_RECOVER_NOT_PROCESSED} " + _RECOVERED
)


class PostgresRecoveryTransaction:
    """Admin recovery on ``spa_app``, inside the request's authorized transaction.

    The tenant is already selected and the admin's membership already locked, so the
    outbox row is locked last, as everywhere else.
    """

    def __init__(self, connection: AsyncConnection) -> None:
        """Wrap the request's connection.

        Args:
            connection (AsyncConnection): Inside the request transaction.
        """
        self._connection = connection

    @property
    def connection(self) -> AsyncConnection:
        """The request's connection: a handler's ``on_terminal`` writes through it."""
        return self._connection

    async def peek(self, outbox_id: UUID) -> Task | None:
        """The row's immutable fields, unlocked, so its business rows can be locked first.

        The actor isn't read (the admin's authority stays metadata-only): the task
        carries the recovery service as its actor, which a terminal callback never uses.

        Args:
            outbox_id (UUID): The row.

        Returns:
            Task | None: The task, or None if there is no such row in this tenant.
        """
        row = (await self._connection.execute(_RECOVER_PEEK, {"id": outbox_id})).one_or_none()
        if row is None:
            return None
        return Task(_envelope(row), row.subject_id, ServiceActor(RECOVERY_ACTOR))

    async def _locked_status(self, outbox_id: UUID) -> str:
        status: str | None = await self._connection.scalar(_RECOVER_LOCK, {"id": outbox_id})
        if status is None:
            raise OutboxMissingError
        return status

    @staticmethod
    def _result(before: str, row: Row[Any] | None) -> Recovered:
        if row is None:
            raise OutboxMovedError
        return Recovered(_envelope(row), before, row.status, row.failure_count, row.lease_gen)

    async def replay(
        self, outbox_id: UUID, expected_replay_count: int, by: HumanIdentity
    ) -> Recovered:
        """Replay as a new generation, recording the admin's oid and directory.

        Args:
            outbox_id (UUID): The row.
            expected_replay_count (int): The generation being replayed.
            by (HumanIdentity): The admin.

        Returns:
            Recovered: The new state.
        """
        before = await self._locked_status(outbox_id)
        params = {"id": outbox_id, "expected": expected_replay_count, "oid": by.oid, "tid": by.tid}
        return self._result(before, (await self._connection.execute(_REPLAY, params)).one_or_none())

    async def fail(
        self,
        outbox_id: UUID,
        expected_replay_count: int,
        expected_failure_count: int,
        expected_lease_gen: int,
    ) -> Recovered:
        """Record one failure on an unleased, unfinished row.

        Args:
            outbox_id (UUID): The row.
            expected_replay_count (int): The generation the admin saw.
            expected_failure_count (int): The count the admin saw.
            expected_lease_gen (int): The lease generation the admin saw; any lease
                taken since (even one that expired without a failure) makes it stale.

        Returns:
            Recovered: The new state.
        """
        before = await self._locked_status(outbox_id)
        params = {
            "id": outbox_id,
            "expected": expected_replay_count,
            "expected_failures": expected_failure_count,
            "expected_gen": expected_lease_gen,
        }
        row = (await self._connection.execute(_FAIL, params)).one_or_none()
        result = self._result(before, row)
        if result.after == "DEAD":
            await self._connection.execute(
                _OBLIGATION,
                {
                    "id": outbox_id,
                    "replay_count": result.envelope.replay_count,
                    "tenant_id": result.envelope.tenant_id,
                },
            )
        return result

    async def audit(
        self,
        tenant_id: UUID,
        actor_pseudonym: str,
        action: str,
        outbox_id: UUID,
        reason: str,
        before: str,
        after: str,
    ) -> None:
        """Append the admin's action.

        Args:
            tenant_id (UUID): The tenant.
            actor_pseudonym (str): The admin's pseudonym.
            action (str): ``outbox.replayed`` or ``outbox.failed``.
            outbox_id (UUID): The row.
            reason (str): The admin's reason code.
            before (str): Status before.
            after (str): Status after.
        """
        await self._connection.execute(
            _AUDIT,
            {
                "tenant_id": tenant_id,
                "kind": "HUMAN",
                "actor": actor_pseudonym,
                "action": action,
                "id": outbox_id,
                "outcome": "SUCCEEDED",
                "reason": reason,
                "before": before,
                "after": after,
            },
        )
