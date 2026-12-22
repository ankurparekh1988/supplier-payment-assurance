"""The agent's reads: one short transaction per call, on a small engine of its own.

Each call runs as the worker until the requester's live memberships are share-locked
and the case head is checked in one statement, then goes read-only and enters the
agent role, which can read only the three agent views. Order, not one snapshot, makes
it safe: a revocation either commits before the lock (refused) or waits until the call
ends (caught by the next check). Every row read is from the pinned revision's
insert-only rows, so a later head change can't alter what this call returns.

Any timeout, database error, failed assertion or failed reset closes the connection
rather than returning it to the pool.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import TextClause, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, create_async_engine

from spa.agent.ports import OPEN_STATUSES, AgentRefusal, Rows, Scope
from spa.app.authz import MATRIX, Permission, Role
from spa.app.lifecycle import WindowClosedError
from spa.db import context
from spa.db.agent_sql import HEAD
from spa.db.auth import DatabaseTarget
from spa.db.window_state import ADMISSION_OPTION, Admission, admit

AGENT_ROLE = "spa_agent_ro"
STATEMENT_MS = 2000
LOCK_MS = 1000
POOL_SECONDS = 1.0
SCREENING = "SCREENING"
SYNTHETIC = "SYNTHETIC"

_LOCK = text("SELECT role FROM auth.lock_my_membership()")
_HEAD = text(HEAD)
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


async def read(
    engine: AsyncEngine,
    scope: Scope,
    template: TextClause | None,
    args: Mapping[str, Any],
    cap: int,
) -> Rows | AgentRefusal:
    """Run one agent read for ``scope``, or refuse it.

    Args:
        engine (AsyncEngine): From :func:`agent_engine`.
        scope (Scope): The binding or qualification scope; checked again here.
        template (TextClause | None): A fixed statement over the agent views, or None to
            run every check and read nothing.
        args (Mapping[str, Any]): The template's bound parameters, already validated.
        cap (int): The most rows the read may release.

    Returns:
        Rows | AgentRefusal: The rows and the checked case status, or why not.
    """
    remaining = _remaining(scope)
    if remaining <= 0:
        return AgentRefusal.RUN_DEADLINE
    try:
        async with asyncio.timeout(remaining):
            return await _call(engine, scope, template, args, cap)
    except TimeoutError:
        return AgentRefusal.RUN_DEADLINE


def _remaining(scope: Scope) -> float:
    return (scope.deadline - datetime.now(UTC)).total_seconds()


async def _call(
    engine: AsyncEngine,
    scope: Scope,
    template: TextClause | None,
    args: Mapping[str, Any],
    cap: int,
) -> Rows | AgentRefusal:
    async with engine.connect() as connection:
        try:
            outcome = await _transaction(connection, scope, template, args, cap)
            await connection.rollback()
            await connection.execution_options(isolation_level="AUTOCOMMIT")
            await connection.execute(_DISCARD)  # outside any transaction
        except (DBAPIError, WindowClosedError, _UnverifiedError):
            await connection.invalidate()
            return AgentRefusal.TOOL_FAILED
        except BaseException:
            await connection.invalidate()
            raise
    return outcome if isinstance(outcome, AgentRefusal) else _released(outcome, scope, cap)


async def _transaction(
    connection: AsyncConnection,
    scope: Scope,
    template: TextClause | None,
    args: Mapping[str, Any],
    cap: int,
) -> "_Read | AgentRefusal":
    await connection.begin()
    milliseconds = int(_remaining(scope) * 1000)
    await connection.execute(
        text(f"SET LOCAL statement_timeout = {max(1, min(STATEMENT_MS, milliseconds))}")
    )
    await connection.execute(text(f"SET LOCAL lock_timeout = {max(1, min(LOCK_MS, milliseconds))}"))
    await admit(connection)
    subject = context.IdentityContext(scope.requester_oid, scope.requester_directory)
    await context.apply(
        connection,
        context.TenantContext(
            scope.tenant_id,
            context.AuthMode.MEMBER,
            perm_screening=scope.perm_screening,
            subject=subject,
        ),
    )
    roles = frozenset(role for (role,) in (await connection.execute(_LOCK)).all())
    refused = rights_refusal(roles, scope)
    if refused is not None:
        return refused
    head = (
        await connection.execute(_HEAD, {"tenant": scope.tenant_id, "case_id": scope.case_id})
    ).first()
    if head is None:
        return AgentRefusal.CASE_NOT_VISIBLE
    refused = head_refusal(head, scope)
    if refused is not None:
        return refused
    settings = {
        "tenant": str(scope.tenant_id),
        "screening": "on" if scope.perm_screening else "off",
        "case_id": str(scope.case_id),
        "revision": str(scope.revision_no),
    }
    await connection.execute(_READ_ONLY)
    await connection.execute(_ROLE)
    await connection.execute(_AGENT_SETTINGS, settings)
    await _verify(connection, settings, milliseconds)
    provenance = list((await connection.execute(_PROVENANCE)).all())
    rows: list[Mapping[str, Any]] = []
    if template is not None:
        result = await connection.execute(template, dict(args))
        rows = [dict(row) for row in result.mappings().fetchmany(cap + 1)]
    return _Read(status=head.status, provenance=provenance, rows=rows)


async def _verify(connection: AsyncConnection, settings: Mapping[str, str], ms: int) -> None:
    found = (await connection.execute(_ASSERT)).one()
    expected = {
        "who": AGENT_ROLE,
        "read_only": "on",
        "statement_ms": str(max(1, min(STATEMENT_MS, ms))),
        "tenant": settings["tenant"],
        "mode": "member",
        "screening": settings["screening"],
        "case_id": settings["case_id"],
        "revision": settings["revision"],
    }
    if found._asdict() != expected:
        raise _UnverifiedError


def rights_refusal(roles: frozenset[str], scope: Scope) -> AgentRefusal | None:
    """Check the requester's live, locked roles against the scope.

    Args:
        roles (frozenset[str]): The roles :func:`auth.lock_my_membership` returned.
        scope (Scope): The scope, with its pinned class and screening right.

    Returns:
        AgentRefusal | None: ``actor_revoked`` without the right to request, or with an
        auditor role; ``case_not_visible`` when the screening right this case needs is
        gone, or no longer matches; else None.
    """
    known = {r for r in Role if r.value in roles}
    permissions = frozenset().union(*(MATRIX[r] for r in known))
    if Permission.INVESTIGATION_REQUEST not in permissions or Role.AUDITOR in known:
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


@dataclass(frozen=True, slots=True)
class _Read:
    """What one transaction read, before the private checks."""

    status: str
    provenance: list[Any]
    rows: list[Mapping[str, Any]]


def _released(read: _Read, scope: Scope, cap: int) -> Rows | AgentRefusal:
    # After rollback and reset: the whole case, then every row, before any is released.
    if len(read.provenance) != 1:
        return AgentRefusal.CASE_NOT_VISIBLE
    [(provenance, case_class)] = read.provenance
    if case_class != scope.restricted_class:
        return AgentRefusal.CLASS_MISMATCH
    if provenance != SYNTHETIC:
        return AgentRefusal.PROVENANCE
    if len(read.rows) > cap:
        return AgentRefusal.ROW_LIMIT
    if any(row.get("restricted_class") != scope.restricted_class for row in read.rows):
        return AgentRefusal.CLASS_MISMATCH
    return Rows(rows=tuple(read.rows), status=read.status)
