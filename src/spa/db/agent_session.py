"""The agent's reads: one short transaction per call, on a small engine of its own.

Each call runs as the worker until the requester's live memberships are share-locked
and the case head is checked in one statement, then goes read-only and enters the
agent role, which can read only the three agent views. Order, not one snapshot, makes
it safe: a revocation either commits before the lock (refused) or waits until the call
ends (caught by the next check). Every row read is from the pinned revision's
insert-only rows, so a later head change can't alter what this call returns.

Binding a run uses the same transaction with no template: the investigation row is
share-locked and checked as the worker's own stale guard checks it, the head is
captured, and the whole case's provenance is read under the agent role.

Any timeout, database error, failed assertion or failed reset closes the connection
rather than returning it to the pool. Binding asks the ledger before its transaction opens;
later calls and ``recheck`` don't, as SPA-24's ledger gate fences dispatch and publication.
"""

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.exc import DBAPIError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from spa.agent.ports import (
    ELIGIBLE,
    OPEN_STATUSES,
    AgentRefusal,
    QualificationScope,
    Rows,
    RunAuthority,
    RunBinding,
    Scope,
    utcnow,
)
from spa.agent.seal import SEAL
from spa.app.authz import MATRIX, Permission, Role
from spa.app.investigations import Investigation, owns
from spa.app.lifecycle import WindowClosedError
from spa.app.spend_runs import Takeover, TakeoverKind
from spa.app.tasks import HumanActor, Task
from spa.db import context
from spa.db.agent_sql import HEAD, TEMPLATES
from spa.db.auth import DatabaseTarget
from spa.db.investigations import PostgresInvestigations
from spa.db.window_state import ADMISSION_OPTION, Admission, admit
from spa.domain.ledger import RUN_WALL_CLOCK, run_id
from spa.domain.states import InvestigationState

AGENT_ROLE = "spa_agent_ro"
STATEMENT_MS = 2000
LOCK_MS = 1000
POOL_SECONDS = 1.0
AUTHORITY_SECONDS = RUN_WALL_CLOCK.total_seconds()
"""The ledger read that finds a run's deadline: no deadline can lie further ahead."""
SCREENING = "SCREENING"

Clock = Callable[[], datetime]

_LOCK = text("SELECT role FROM auth.lock_my_membership()")
_HEAD = text(HEAD)
_SCREENING_ON = text("SELECT set_config('app.perm_screening', 'on', true)")
# Bounds every wait and statement by the deadline; values are milliseconds.
_TIMEOUTS = text(
    "SELECT set_config('statement_timeout', :statement, true), "
    "set_config('lock_timeout', :lock, true)"
)
_READ_ONLY = text("SET TRANSACTION READ ONLY")
_ROLE = text(f"SET LOCAL ROLE {AGENT_ROLE}")
_AGENT_SETTINGS = text(
    "SELECT set_config('app.tenant_id', :tenant, true), "
    "set_config('app.auth_mode', 'member', true), "
    "set_config('app.perm_screening', :screening, true), "
    "set_config('app.agent_case', :case_id, true), "
    "set_config('app.agent_revision', :revision, true)"
)
_ASSERT = text(
    "SELECT current_user AS who, current_setting('transaction_read_only') AS read_only, "
    "(SELECT setting FROM pg_catalog.pg_settings WHERE name = 'statement_timeout') "
    "AS statement_ms, "
    "current_setting('app.tenant_id', true) AS tenant, "
    "current_setting('app.auth_mode', true) AS mode, "
    "current_setting('app.perm_screening', true) AS screening, "
    "current_setting('app.agent_case', true) AS case_id, "
    "current_setting('app.agent_revision', true) AS revision"
)
_PROVENANCE = text("SELECT provenance, restricted_class FROM spa.agent_case")
_DISCARD = text("DISCARD ALL")


class _UnverifiedError(Exception):
    """The agent transaction isn't in the state it was put in."""


@dataclass(frozen=True, slots=True)
class _Who:
    """The requester whose memberships the worker locks, in their tenant."""

    tenant_id: UUID
    oid: UUID
    directory: UUID
    perm_screening: bool


@dataclass(frozen=True, slots=True)
class _Pin:
    """What the agent phase is pinned to, as checked by the worker."""

    case_id: UUID
    revision_no: int
    status: str
    restricted_class: str
    perm_screening: bool


@dataclass(frozen=True, slots=True)
class _Read:
    """What one transaction read, before the private checks."""

    pin: _Pin
    provenance: list[Any]
    rows: list[Mapping[str, Any]]


Prelude = Callable[[AsyncConnection, frozenset[str]], Awaitable[_Pin | AgentRefusal]]
"""The worker's checks after the membership lock: rights, rows, head; the pin or why not."""


def agent_engine(target: DatabaseTarget, *, admission: Admission | None = None) -> AsyncEngine:
    """Create the worker's second, single-connection engine for agent reads.

    The prepared-statement caches are off in SQLAlchemy and asyncpg, so ``DISCARD ALL``
    can't leave a cached statement pointing at nothing.

    Args:
        target (DatabaseTarget): The worker identity's URL and driver arguments.
        admission (Admission | None): As for :func:`spa.db.engine.runtime_engine`.

    Returns:
        AsyncEngine: The engine. The caller disposes it.
    """
    options = {} if admission is None else {ADMISSION_OPTION: admission}
    return create_async_engine(
        target.url.update_query_dict({"prepared_statement_cache_size": "0"}),
        connect_args={**target.connect_args, "statement_cache_size": 0},
        pool_size=1,
        max_overflow=0,
        pool_timeout=POOL_SECONDS,
        pool_reset_on_return="rollback",
        pool_pre_ping=True,
        hide_parameters=True,
        isolation_level="READ COMMITTED",
        execution_options=options,
    )


class PostgresAgentReads:
    """:class:`spa.agent.ports.AgentReads` over the agent engine and the ledger."""

    def __init__(
        self,
        engine: AsyncEngine,
        authority: RunAuthority,
        *,
        clock: Clock = utcnow,
        templates: Mapping[str, str] = TEMPLATES,
    ) -> None:
        """Wire the reads.

        Args:
            engine (AsyncEngine): From :func:`agent_engine`.
            authority (RunAuthority): The ledger's run authority.
            clock (Clock): The time every deadline is measured with.
            templates (Mapping[str, str]): The fixed statements, by name.
        """
        self._engine = engine
        self._authority = authority
        self._clock = clock
        self._templates = {name: text(sql) for name, sql in templates.items()}

    async def bind_run(
        self, task: Task, rid: UUID, lease_gen: int, takeover: Takeover
    ) -> RunBinding | AgentRefusal:
        """Bind a started run to its investigation, case and requester, or refuse.

        Args:
            task (Task): The verified run task.
            rid (UUID): The run id the runner computed and took over.
            lease_gen (int): The lease generation the runner passed to that takeover.
            takeover (Takeover): Exactly what that takeover returned.

        Returns:
            RunBinding | AgentRefusal: The binding, or the first check that failed.
        """
        actor, envelope, subject_id = task.actor, task.envelope, task.subject_id
        if not isinstance(actor, HumanActor) or subject_id is None:
            return AgentRefusal.RUN_NOT_OWNED
        if takeover.kind is not TakeoverKind.STARTED:
            return AgentRefusal.RUN_NOT_STARTED
        try:
            # The deadline isn't known until this read answers, so bound it by the longest.
            async with asyncio.timeout(AUTHORITY_SECONDS):
                running = await self._authority.running(
                    rid, envelope.tenant_id, envelope.outbox_id, lease_gen
                )
        except TimeoutError:
            return AgentRefusal.RUN_DEADLINE
        if isinstance(running, AgentRefusal):
            return running
        if running.generation != takeover.generation:
            return AgentRefusal.RUN_NOT_STARTED
        deadline = running.dispatch_deadline

        def row_check(row: Investigation) -> AgentRefusal | None:
            if not owns(row, task, InvestigationState.RUNNING) or (
                run_id(row.tenant_id, row.id, row.run_no, row.attempt) != rid
            ):
                return AgentRefusal.RUN_NOT_OWNED
            return None

        found = await bind_subject(
            self._engine, envelope.tenant_id, subject_id, (actor.tid, actor.oid), deadline,
            row_check, clock=self._clock,
        )  # fmt: skip
        if isinstance(found, AgentRefusal):
            return found
        row, head, perm_screening = found
        return RunBinding(
            tenant_id=envelope.tenant_id,
            requester_directory=actor.tid,
            requester_oid=actor.oid,
            investigation_id=row.id,
            run_no=row.run_no,
            attempt=row.attempt,
            run_id=rid,
            outbox_id=envelope.outbox_id,
            lease_gen=lease_gen,
            ledger_generation=running.generation,
            dispatch_deadline=deadline,
            case_id=row.case_id,
            status=head.status,
            case_version=head.version,
            revision_no=head.revision_no,
            build_id=head.build_id,
            build_generation=head.build_generation,
            restricted_class=head.restricted_class,
            perm_screening=perm_screening,
            seal=SEAL,
        )

    async def recheck(self, binding: RunBinding) -> AgentRefusal | None:
        """The lock, rights and head checks again, with no template: before every protected use.

        Args:
            binding (RunBinding): The run's binding.

        Returns:
            AgentRefusal | None: Why the binding no longer holds, or None if it does.
        """
        outcome = await read(self._engine, binding, None, {}, 0, clock=self._clock)
        return outcome if isinstance(outcome, AgentRefusal) else None

    async def read(
        self, scope: Scope, template: str | None, args: Mapping[str, Any], cap: int
    ) -> Rows | AgentRefusal:
        """As :func:`read`, with this instance's engine and clock and a template by name.

        Raises:
            KeyError: For a template name this instance doesn't hold.
        """
        statement = None if template is None else self._templates[template]
        return await read(self._engine, scope, statement, args, cap, clock=self._clock)


RowCheck = Callable[[Investigation], AgentRefusal | None]


async def bind_subject(
    engine: AsyncEngine,
    tenant_id: UUID,
    investigation_id: UUID,
    requester: tuple[UUID, UUID],
    deadline: datetime,
    row_check: RowCheck,
    *,
    clock: Clock = utcnow,
) -> tuple[Investigation, Any, bool] | AgentRefusal:
    """Steps 1-12 with no template, binding an investigation, its requester and its case.

    Shared by :meth:`PostgresAgentReads.bind_run` (a running, owned run) and the
    qualification scope (a terminal one): only ``row_check`` differs.

    Args:
        engine (AsyncEngine): From :func:`agent_engine`.
        tenant_id (UUID): The tenant.
        investigation_id (UUID): The investigation.
        requester (tuple[UUID, UUID]): Its requester's directory and object id.
        deadline (datetime): When the read must have finished.
        row_check (RowCheck): The caller's own test of the share-locked investigation row.
        clock (Clock): The time the deadline is measured with.

    Returns:
        tuple[Investigation, Any, bool] | AgentRefusal: The row, the checked head and the
        screening setting the case pins, or the first check that failed.
    """
    captured: dict[str, Any] = {}

    async def prelude(connection: AsyncConnection, roles: frozenset[str]) -> _Pin | AgentRefusal:
        permissions = _permissions(roles)
        if not _may_request(roles, permissions):
            return AgentRefusal.ACTOR_REVOKED
        screening = Permission.SCREENING_READ in permissions
        if screening:  # the requester's own right, to see the case's rows if SCREENING
            await connection.execute(_SCREENING_ON)
        row = await PostgresInvestigations(connection).share(tenant_id, investigation_id)
        if clock() >= deadline:
            return AgentRefusal.RUN_DEADLINE  # after the row lock's wait
        if row is None or (row.requester_directory, row.requester_oid) != requester:
            return AgentRefusal.RUN_NOT_OWNED
        refused = row_check(row)
        if refused is not None:
            return refused
        head = (await connection.execute(_HEAD, _case(tenant_id, row.case_id))).first()
        if head is None:
            return AgentRefusal.CASE_NOT_VISIBLE
        if head.status not in OPEN_STATUSES:
            return AgentRefusal.CASE_CLOSED
        if not head.current or head.build_id is None:
            return AgentRefusal.EVIDENCE_NOT_CURRENT
        captured.update(row=row, head=head)
        return _Pin(
            case_id=row.case_id,
            revision_no=head.revision_no,
            status=head.status,
            restricted_class=head.restricted_class,
            perm_screening=head.restricted_class == SCREENING and screening,
        )

    who = _Who(tenant_id, requester[1], requester[0], perm_screening=False)
    read = await _session(engine, deadline, clock, who, prelude, None, {}, 0)
    if isinstance(read, AgentRefusal):
        return read
    released = _released(read, 0)
    if isinstance(released, AgentRefusal):
        return released
    return captured["row"], captured["head"], read.pin.perm_screening


async def read(
    engine: AsyncEngine,
    scope: Scope,
    template: TextClause | None,
    args: Mapping[str, Any],
    cap: int,
    *,
    clock: Clock = utcnow,
) -> Rows | AgentRefusal:
    """Run one agent read for ``scope``, or refuse it.

    Args:
        engine (AsyncEngine): From :func:`agent_engine`.
        scope (Scope): The binding or qualification scope; checked again here.
        template (TextClause | None): A fixed statement over the agent views, or None to
            run every check and read nothing.
        args (Mapping[str, Any]): The template's bound parameters, already validated.
        cap (int): The most rows the read may release.
        clock (Clock): The time the scope's deadline is measured with.

    Returns:
        Rows | AgentRefusal: The rows and the checked case status, or why not.

    Raises:
        TypeError: For anything but a sealed :class:`RunBinding` or :class:`QualificationScope`.
    """
    if not isinstance(scope, RunBinding | QualificationScope):
        raise TypeError("an agent read needs a scope from the binding code")

    async def prelude(connection: AsyncConnection, roles: frozenset[str]) -> _Pin | AgentRefusal:
        refused = rights_refusal(roles, scope)
        if refused is not None:
            return refused
        head = (await connection.execute(_HEAD, _case(scope.tenant_id, scope.case_id))).first()
        if head is None:
            return AgentRefusal.CASE_NOT_VISIBLE
        refused = head_refusal(head, scope)
        if refused is not None:
            return refused
        return _Pin(
            scope.case_id, scope.revision_no, head.status, scope.restricted_class,
            scope.perm_screening,
        )  # fmt: skip

    who = _Who(
        scope.tenant_id, scope.requester_oid, scope.requester_directory, scope.perm_screening
    )
    outcome = await _session(engine, scope.deadline, clock, who, prelude, template, args, cap)
    return outcome if isinstance(outcome, AgentRefusal) else _released(outcome, cap)


def _case(tenant_id: UUID, case_id: UUID) -> dict[str, UUID]:
    return {"tenant": tenant_id, "case_id": case_id}


async def _session(
    engine: AsyncEngine,
    deadline: datetime,
    clock: Clock,
    who: _Who,
    prelude: Prelude,
    template: TextClause | None,
    args: Mapping[str, Any],
    cap: int,
) -> _Read | AgentRefusal:
    remaining = (deadline - clock()).total_seconds()
    if remaining <= 0:
        return AgentRefusal.RUN_DEADLINE
    try:
        async with asyncio.timeout(remaining):
            outcome = await _call(engine, deadline, clock, who, prelude, template, args, cap)
    except TimeoutError:
        return AgentRefusal.RUN_DEADLINE
    if not isinstance(outcome, AgentRefusal) and clock() >= deadline:
        return AgentRefusal.RUN_DEADLINE  # before anything is released
    return outcome


async def _call(
    engine: AsyncEngine,
    deadline: datetime,
    clock: Clock,
    who: _Who,
    prelude: Prelude,
    template: TextClause | None,
    args: Mapping[str, Any],
    cap: int,
) -> _Read | AgentRefusal:
    try:
        async with engine.connect() as connection:
            try:
                outcome = await _transaction(
                    connection, deadline, clock, who, prelude, template, args, cap
                )
                await connection.rollback()
                await connection.execution_options(isolation_level="AUTOCOMMIT")
                await connection.execute(_DISCARD)  # outside any transaction
            except (DBAPIError, WindowClosedError, _UnverifiedError):
                await connection.invalidate()
                return AgentRefusal.TOOL_FAILED
            except BaseException:
                await connection.invalidate()
                raise
    # A full pool or a failed connect, before any statement ran. The driver's own
    # TimeoutError is an OSError; the run's deadline arrives as cancellation instead.
    except (SQLAlchemyError, OSError):
        return AgentRefusal.TOOL_FAILED
    return outcome


async def _transaction(
    connection: AsyncConnection,
    deadline: datetime,
    clock: Clock,
    who: _Who,
    prelude: Prelude,
    template: TextClause | None,
    args: Mapping[str, Any],
    cap: int,
) -> _Read | AgentRefusal:
    await connection.begin()
    ms = max(1, int((deadline - clock()).total_seconds() * 1000))
    timeouts = {"statement": str(min(STATEMENT_MS, ms)), "lock": str(min(LOCK_MS, ms))}
    await connection.execute(_TIMEOUTS, timeouts)
    await admit(connection)
    subject = context.IdentityContext(who.oid, who.directory)
    await context.apply(
        connection,
        context.TenantContext(
            who.tenant_id, context.AuthMode.MEMBER, perm_screening=who.perm_screening,
            subject=subject,
        ),
    )  # fmt: skip
    roles = frozenset(role for (role,) in (await connection.execute(_LOCK)).all())
    if clock() >= deadline:
        return AgentRefusal.RUN_DEADLINE  # after the membership lock's wait
    pin = await prelude(connection, roles)
    if isinstance(pin, AgentRefusal):
        return pin
    if clock() >= deadline:
        return AgentRefusal.RUN_DEADLINE
    settings = {
        "tenant": str(who.tenant_id),
        "screening": "on" if pin.perm_screening else "off",
        "case_id": str(pin.case_id),
        "revision": str(pin.revision_no),
    }
    await connection.execute(_READ_ONLY)
    await connection.execute(_ROLE)
    await connection.execute(_AGENT_SETTINGS, settings)
    await _verify(connection, settings, min(STATEMENT_MS, ms))
    provenance = list((await connection.execute(_PROVENANCE)).all())
    rows: list[Mapping[str, Any]] = []
    if template is not None:
        result = await connection.execute(template, dict(args))
        rows = [dict(row) for row in result.mappings().fetchmany(cap + 1)]
    return _Read(pin, provenance, rows)


async def _verify(
    connection: AsyncConnection, settings: Mapping[str, str], statement_ms: int
) -> None:
    found = (await connection.execute(_ASSERT)).one()
    expected = {
        "who": AGENT_ROLE,
        "read_only": "on",
        "statement_ms": str(statement_ms),
        "tenant": settings["tenant"],
        "mode": "member",
        "screening": settings["screening"],
        "case_id": settings["case_id"],
        "revision": settings["revision"],
    }
    if found._asdict() != expected:
        raise _UnverifiedError


def _permissions(roles: frozenset[str]) -> frozenset[Permission]:
    known = [r for r in Role if r.value in roles]
    return frozenset().union(*(MATRIX[r] for r in known))


def _may_request(roles: frozenset[str], permissions: frozenset[Permission]) -> bool:
    # Both rights by name: equal in today's matrix, but a role may one day hold only one.
    needed = {Permission.INVESTIGATION_REQUEST, Permission.CASE_READ}
    return needed <= permissions and Role.AUDITOR.value not in roles


def rights_refusal(roles: frozenset[str], scope: Scope) -> AgentRefusal | None:
    """Check the requester's live, locked roles against the scope.

    Args:
        roles (frozenset[str]): The roles :func:`auth.lock_my_membership` returned.
        scope (Scope): The scope, with its pinned class and screening right.

    Returns:
        AgentRefusal | None: ``actor_revoked`` without the rights to request and to read
        cases, or with an auditor role; ``case_not_visible`` when the screening right
        this case needs is gone, or no longer matches; else None.
    """
    permissions = _permissions(roles)
    if not _may_request(roles, permissions):
        return AgentRefusal.ACTOR_REVOKED
    screening = scope.restricted_class == SCREENING and Permission.SCREENING_READ in permissions
    if screening != scope.perm_screening:
        return AgentRefusal.CASE_NOT_VISIBLE
    return None


def head_refusal(head: Any, scope: Scope) -> AgentRefusal | None:
    """Compare the head statement's row with the scope.

    Args:
        head (Any): The row from the head statement.
        scope (Scope): The scope.

    Returns:
        AgentRefusal | None: Why the case can't be read as scoped, or None.
    """
    if head.status not in OPEN_STATUSES:
        return AgentRefusal.CASE_CLOSED
    pinned = (scope.status, scope.revision_no, scope.restricted_class)
    if (head.status, head.revision_no, head.restricted_class) != pinned:
        return AgentRefusal.CASE_CHANGED
    if not head.current:
        return AgentRefusal.EVIDENCE_NOT_CURRENT
    if (head.build_id, head.build_generation) != (scope.build_id, scope.build_generation):
        return AgentRefusal.CASE_CHANGED
    return None


def _released(read: _Read, cap: int) -> Rows | AgentRefusal:
    # After rollback and reset: the whole case, then every row, before any is released.
    pinned = read.pin.restricted_class
    if len(read.provenance) != 1:
        return AgentRefusal.CASE_NOT_VISIBLE
    [(provenance, case_class)] = read.provenance
    if case_class != pinned:
        return AgentRefusal.CLASS_MISMATCH
    if provenance not in ELIGIBLE:
        return AgentRefusal.PROVENANCE
    if len(read.rows) > cap:
        return AgentRefusal.ROW_LIMIT
    if any(row.get("restricted_class") != pinned for row in read.rows):
        return AgentRefusal.CLASS_MISMATCH
    return Rows(rows=tuple(read.rows), status=read.pin.status, provenance=provenance)
