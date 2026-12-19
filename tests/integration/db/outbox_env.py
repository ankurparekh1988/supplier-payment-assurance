"""Shared setup for the outbox tests: a migrated database, real logins and real queues.

Effects go to ``it_effects``, a schema this test database alone has: production
migrations never contain a test handler or its table.
"""

import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from spa.adapters.storage_queue import StorageQueue
from spa.app.authz import Permission
from spa.app.dispatch import Dispatcher
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.queue import MessageQueue, QueueMessage
from spa.app.tasks import (
    Consumer,
    EffectScope,
    Handler,
    HandlerFailedError,
    Lease,
    Task,
    Timings,
)
from spa.db import context
from spa.db.outbox import (
    PostgresDispatchStore,
    PostgresPruneStore,
    PostgresWorkerStore,
    PostgresWorkerTransaction,
)
from spa.domain.envelope import Envelope
from tests.integration.db.support import (
    Cluster,
    connect,
    migrate,
    provision_database,
    recreate_database,
    run,
)
from tests.integration.queue_support import scratch_queue
from tests.tokens import DIRECTORY

DATABASE = "spa_outbox_it"
TENANT_A = UUID("00000000-0000-4000-8000-0000000005a1")
TENANT_B = UUID("00000000-0000-4000-8000-0000000005b1")
CLERK = UUID("22000000-0000-4000-8000-000000000001")  # ap_clerk in A: invoice.register
ANALYST = UUID("22000000-0000-4000-8000-000000000002")  # analyst in A: no invoice.register
EVENT = "it_effect"
SERVICE = "it_service"
VISIBILITY = timedelta(seconds=30)
FAST = Timings(heartbeat=timedelta(milliseconds=200), failure_backoff=timedelta(seconds=1))

_GRANTS = [(TENANT_A, CLERK, "ap_clerk"), (TENANT_A, ANALYST, "assurance_analyst")]
_TEST_SCHEMA = [
    "CREATE SCHEMA it_effects",
    "CREATE TABLE it_effects.effect (outbox_id uuid NOT NULL, tenant_id uuid NOT NULL, "
    "gen bigint NOT NULL)",
    "CREATE TABLE it_effects.refusal (outbox_id uuid NOT NULL, outcome text NOT NULL)",
    "CREATE TABLE it_effects.terminal (outbox_id uuid NOT NULL)",
    # A business row the handler locks before the fence (keyed by the task, for tests).
    "CREATE TABLE it_effects.subject (id uuid PRIMARY KEY, touched integer NOT NULL DEFAULT 0)",
    "GRANT USAGE ON SCHEMA it_effects TO spa_worker",
    "GRANT SELECT, INSERT ON it_effects.effect, it_effects.refusal TO spa_worker",
    "GRANT SELECT, UPDATE ON it_effects.subject TO spa_worker",
    "GRANT SELECT, INSERT ON it_effects.terminal TO spa_worker, spa_app",
]


async def _seed(cluster: Cluster) -> None:
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        for statement in _TEST_SCHEMA:
            await admin.exec_driver_sql(statement)
        for tenant in (TENANT_A, TENANT_B):
            await admin.execute(
                text("INSERT INTO spa.tenant (id, status) VALUES (:t, 'ACTIVE')"), {"t": tenant}
            )
        for tenant, subject, role in _GRANTS:
            await admin.execute(
                text(
                    "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
                    "VALUES (:t, :s, 'MEMBER') ON CONFLICT DO NOTHING"
                ),
                {"t": tenant, "s": subject},
            )
            await admin.execute(
                text(
                    "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, "
                    "role) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', :r)"
                ),
                {"t": tenant, "s": subject, "d": DIRECTORY, "r": role},
            )


@pytest.fixture(scope="module")
def outbox_db(cluster: Cluster) -> Iterator[str]:
    run(recreate_database(DATABASE))
    run(provision_database(cluster, DATABASE))
    result = migrate(cluster, "upgrade", "head", database=DATABASE)
    assert result.returncode == 0, result.stderr
    run(_seed(cluster))
    yield DATABASE


@dataclass
class Script:
    """What the test handler does; each test sets only what it needs."""

    prepare_fails: bool = False
    apply_fails: bool = False
    apply_statement: str | None = None
    """SQL ``apply`` runs first, e.g. to hit a real statement timeout."""
    during_prepare: Callable[[Task, Lease], Awaitable[None]] | None = None
    prepared: list[UUID] = field(default_factory=list)
    calls: list[str] = field(default_factory=list)
    """Which final-transaction hooks were entered, in order."""
    terminal: bool = False
    """Register ``on_terminal`` (it records the task in ``it_effects.terminal``)."""
    after_commit_fails: bool = False
    committed: list[object] = field(default_factory=list)
    """What ``after_commit`` was handed, in order."""


def handler(script: Script | None = None, permission: Permission | None = None) -> Handler:
    script = script or Script()

    async def prepare(task: Task, lease: Lease) -> object:
        script.prepared.append(task.envelope.outbox_id)
        if script.during_prepare is not None:
            await script.during_prepare(task, lease)
        if script.prepare_fails:
            raise HandlerFailedError("prepare failed")
        return lease.gen

    async def lock_rows(task: Task, scope: EffectScope) -> None:
        script.calls.append("lock_rows")
        assert isinstance(scope, PostgresWorkerTransaction)
        await scope.connection.execute(
            text("SELECT 1 FROM it_effects.subject WHERE id = :o FOR UPDATE"),
            {"o": task.envelope.outbox_id},
        )

    async def apply(task: Task, prepared: object, scope: EffectScope) -> object:
        script.calls.append("apply")
        if script.apply_fails:
            raise HandlerFailedError("apply failed")
        assert isinstance(scope, PostgresWorkerTransaction)
        if script.apply_statement is not None:
            await scope.connection.execute(text(script.apply_statement))
        await scope.connection.execute(
            text("INSERT INTO it_effects.effect (outbox_id, tenant_id, gen) VALUES (:o, :t, :g)"),
            {"o": task.envelope.outbox_id, "t": task.envelope.tenant_id, "g": prepared},
        )
        await scope.connection.execute(
            text("UPDATE it_effects.subject SET touched = touched + 1 WHERE id = :o"),
            {"o": task.envelope.outbox_id},
        )
        return ("applied", prepared)

    async def on_refused(task: Task, refusal: str, scope: EffectScope) -> None:
        script.calls.append("on_refused")
        assert isinstance(scope, PostgresWorkerTransaction)
        await scope.connection.execute(
            text("INSERT INTO it_effects.refusal (outbox_id, outcome) VALUES (:o, :r)"),
            {"o": task.envelope.outbox_id, "r": refusal},
        )

    async def on_terminal(task: Task, scope: EffectScope) -> None:
        script.calls.append("on_terminal")
        connection = getattr(scope, "connection", None)
        assert connection is not None
        await connection.execute(
            text("INSERT INTO it_effects.terminal (outbox_id) VALUES (:o)"),
            {"o": task.envelope.outbox_id},
        )

    async def after_commit(task: Task, applied: object) -> None:
        script.committed.append(applied)
        if script.after_commit_fails:
            raise RuntimeError("publication failed")

    return Handler(
        event_type=EVENT,
        permission=permission or Permission.INVOICE_REGISTER,
        services=frozenset({SERVICE}),
        prepare=prepare,
        apply=apply,
        on_refused=on_refused,
        lock_rows=lock_rows,
        on_terminal=on_terminal if script.terminal else None,
        after_commit=after_commit,
    )


def open_gate() -> Gate:
    return Gate(LocalOpenWindow(), RunMode.NORMAL)


@dataclass(repr=False)  # holds passwords and the envelope key: never printed
class Env:
    cluster: Cluster
    worker: AsyncEngine
    dispatcher_engine: AsyncEngine
    app: AsyncEngine
    work: StorageQueue
    poison: StorageQueue
    key: bytes

    async def sql(self, statement: str, **params: Any) -> list[Any]:
        async with connect(self.cluster, "admin", database=DATABASE) as admin, admin.begin():
            result = await admin.execute(text(statement), params)
            return list(result.all()) if result.returns_rows else []

    async def insert(
        self,
        tenant: UUID = TENANT_A,
        *,
        actor: tuple[UUID, UUID] | str = (CLERK, DIRECTORY),
        dedup: str | None = None,
        event: str = EVENT,
    ) -> Envelope:
        """Insert a task the way a use case would: as spa_app, in its tenant."""
        human = isinstance(actor, tuple)
        outbox_id = uuid4()
        dedup_key = dedup or f"it:{uuid4()}"
        params: dict[str, Any] = {
            "id": outbox_id,
            "t": tenant,
            "e": event,
            "d": dedup_key,
            "kind": "HUMAN" if human else "SERVICE",
            "oid": actor[0] if isinstance(actor, tuple) else None,
            "tid": actor[1] if isinstance(actor, tuple) else None,
            "svc": None if human else actor,
        }
        async with self.app.begin() as connection:
            await context.apply(connection, context.TenantContext(tenant, context.AuthMode.SERVICE))
            row = (
                await connection.execute(
                    text(
                        "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, "
                        "actor_kind, actor_oid, actor_directory_tid, actor_service) VALUES "
                        "(:id, :t, :e, :d, :kind, :oid, :tid, :svc) RETURNING created_at"
                    ),
                    params,
                )
            ).one()
        return Envelope(outbox_id, tenant, event, dedup_key, row.created_at, 0)

    async def row(self, envelope: Envelope) -> Any:
        rows = await self.sql("SELECT * FROM spa.outbox WHERE id = :id", id=envelope.outbox_id)
        return rows[0] if rows else None

    async def effects(self, envelope: Envelope) -> int:
        (count,) = (
            await self.sql(
                "SELECT count(*) FROM it_effects.effect WHERE outbox_id = :id",
                id=envelope.outbox_id,
            )
        )[0]
        return int(count)

    async def processed(self, envelope: Envelope) -> int:
        (count,) = (
            await self.sql(
                "SELECT count(*) FROM spa.processed_event WHERE outbox_id = :id",
                id=envelope.outbox_id,
            )
        )[0]
        return int(count)

    async def audits(self, envelope: Envelope) -> list[Any]:
        return await self.sql(
            "SELECT tenant_id, actor_kind, action, outcome, reason, before_state, after_state "
            "FROM spa.audit_event WHERE object_id = :id ORDER BY occurred_at",
            id=envelope.outbox_id,
        )

    async def age(self, envelope: Envelope, minutes: float) -> Envelope:
        """Move the row's creation (and any publication) back in database time.

        Returns the envelope as the row now is: creation time is a signed field.
        """
        rows = await self.sql(
            "UPDATE spa.outbox SET created_at = created_at - make_interval(secs => :s), "
            "last_published_at = last_published_at - make_interval(secs => :s) WHERE id = :id "
            "RETURNING created_at",
            s=minutes * 60,
            id=envelope.outbox_id,
        )
        return replace(envelope, created_at=rows[0].created_at)

    async def age_attempts(self, minutes: float) -> None:
        """Move every recorded send attempt back in database time."""
        for table, column in (
            ("spa.outbox", "publish_attempted_at"),
            ("spa.poison_obligation", "attempted_at"),
        ):
            await self.sql(
                f"UPDATE {table} SET {column} = {column} - make_interval(secs => :s) "
                f"WHERE {column} IS NOT NULL",
                s=minutes * 60,
            )

    async def expire_lease(self, envelope: Envelope) -> None:
        await self.sql(
            "UPDATE spa.outbox SET lease_until = clock_timestamp() - interval '1 second' "
            "WHERE id = :id AND lease_until IS NOT NULL",
            id=envelope.outbox_id,
        )

    def store(self) -> PostgresWorkerStore:
        return PostgresWorkerStore(self.worker)

    def consumer(
        self,
        handlers: dict[str, Handler] | None = None,
        gate: Gate | None = None,
        timings: Timings = FAST,
    ) -> Consumer:
        chosen = {EVENT: handler()} if handlers is None else handlers
        return Consumer(self.store(), self.work, self.key, chosen, gate or open_gate(), timings)

    def dispatcher(
        self, work: MessageQueue | None = None, poison: MessageQueue | None = None
    ) -> Dispatcher:
        return Dispatcher(
            PostgresDispatchStore(self.dispatcher_engine),
            work or self.work,
            poison or self.poison,
            self.key,
            open_gate(),
        )

    def pruner_store(self) -> PostgresPruneStore:
        return PostgresPruneStore(self.worker)

    async def received(self, queue: StorageQueue | None = None) -> list[QueueMessage]:
        """Everything currently visible, hidden for the test's visibility window."""
        found: list[QueueMessage] = []
        while batch := await (queue or self.work).receive(32, VISIBILITY):
            found.extend(batch)
        return found


def _engine(cluster: Cluster, role: str) -> AsyncEngine:
    return create_async_engine(cluster.url(role, DATABASE), poolclass=NullPool)


@pytest.fixture(name="env")
async def outbox_env(cluster: Cluster, outbox_db: str) -> AsyncIterator[Env]:
    engines = {role: _engine(cluster, role) for role in ("spa_worker", "spa_dispatcher", "spa_app")}
    # Each test starts with no outbox work, so sweeps see only its own rows.
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.exec_driver_sql(
            "TRUNCATE spa.poison_obligation, spa.processed_event, spa.outbox, "
            "it_effects.effect, it_effects.refusal, it_effects.subject"
        )
    try:
        async with scratch_queue("work") as work, scratch_queue("poison") as poison:
            yield Env(
                cluster,
                engines["spa_worker"],
                engines["spa_dispatcher"],
                engines["spa_app"],
                work,
                poison,
                secrets.token_bytes(32),
            )
    finally:
        for engine in engines.values():
            await engine.dispose()
