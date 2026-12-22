"""Shared setup for the agent read tests: a built case, a requester, a scope, an engine."""

from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncEngine

from spa.agent.ports import QualificationScope
from spa.agent.seal import SEAL
from spa.db.agent_session import agent_engine
from spa.db.auth import password_target
from spa.db.window_state import Admission
from tests.integration.db.case_env import builder, covered_world
from tests.integration.db.ingest_env import DATABASE, TENANT_A, Env
from tests.integration.db.support import connect

DIRECTORY = UUID("7d1c0c0e-5a8e-4b7e-9c55-0f1d2a3b4c5d")
"""The requesters' directory (``tid``); synthetic."""


async def built(env: Env, september: list[list[str]], tenant: UUID = TENANT_A) -> list[Any]:
    """Build cases for ``tenant`` and return them, oldest first."""
    await covered_world(env, september, tenant)
    result = await builder(env).run(tenant)
    assert result.outcome.value == "SEALED", result
    return await env.sql(
        "SELECT id, status, revision_no FROM spa.review_case WHERE tenant_id = :t "
        "ORDER BY created_at, id",
        t=tenant,
    )


async def requester(
    env: Env, tenant: UUID = TENANT_A, roles: Sequence[str] = ("assurance_analyst",)
) -> UUID:
    """Seed a new person holding ``roles`` in ``tenant``; return their object id."""
    oid = uuid4()
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(
            text(
                "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
                "VALUES (:t, :s, 'MEMBER')"
            ),
            {"t": tenant, "s": oid},
        )
        for role in roles:
            await admin.execute(
                text(
                    "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, "
                    "kind, role) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', :r)"
                ),
                {"t": tenant, "s": oid, "d": DIRECTORY, "r": role},
            )
    return oid


async def scope_for(
    env: Env, case_id: UUID, oid: UUID, tenant: UUID = TENANT_A, *, seconds: float = 60.0
) -> QualificationScope:
    """The case as it stands now, read by an administrator, for ``oid``."""
    [head] = await env.sql(
        "SELECT c.status, c.revision_no, c.restricted_class, b.id AS build_id, b.generation "
        "FROM spa.review_case c JOIN spa.case_build_case p ON p.tenant_id = c.tenant_id "
        "AND p.case_id = c.id AND p.revision_no = c.revision_no "
        "JOIN spa.case_build b ON b.tenant_id = p.tenant_id AND b.id = p.build_id "
        "WHERE c.tenant_id = :t AND c.id = :c ORDER BY b.generation DESC LIMIT 1",
        t=tenant,
        c=case_id,
    )
    return QualificationScope(
        tenant_id=tenant,
        requester_directory=DIRECTORY,
        requester_oid=oid,
        case_id=case_id,
        status=head.status,
        revision_no=head.revision_no,
        build_id=head.build_id,
        build_generation=head.generation,
        restricted_class=head.restricted_class,
        perm_screening=False,
        deadline=datetime.now(UTC) + timedelta(seconds=seconds),
        seal=SEAL,
    )


def later(scope: QualificationScope, seconds: float) -> QualificationScope:
    """The same scope with a deadline ``seconds`` from now."""
    return replace(scope, deadline=datetime.now(UTC) + timedelta(seconds=seconds))


@dataclass
class Pool:
    """Counts of the agent engine's pool events."""

    connects: int = 0
    invalidations: int = 0


@asynccontextmanager
async def agent(
    env: Env, admission: Admission | None = None
) -> AsyncIterator[tuple[AsyncEngine, Pool]]:
    """The agent engine on the worker login, with its pool events counted."""
    url = env.cluster.url("spa_worker", DATABASE)
    target = password_target(url.set(password=None).render_as_string(), url.password)
    engine = agent_engine(target, admission=admission)
    pool = Pool()

    def _connected(*_: object) -> None:
        pool.connects += 1

    def _invalidated(*_: object) -> None:
        pool.invalidations += 1

    event.listen(engine.sync_engine, "connect", _connected)
    event.listen(engine.sync_engine, "invalidate", _invalidated)
    try:
        yield engine, pool
    finally:
        await engine.dispose()
