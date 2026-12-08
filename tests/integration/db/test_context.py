"""Security context on pooled connections: nothing survives the transaction.

Each test uses a one-connection pool and checks ``pg_backend_pid()`` to prove the next
checkout really is the same physical connection (or, after invalidation, a new one).
"""

import asyncio
from collections.abc import AsyncIterator
from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from spa.db import context
from spa.db.auth import password_target
from spa.db.context import AuthMode, Engagement, IdentityContext, TenantContext
from spa.db.engine import runtime_engine
from tests.integration.db.seed import DIRECTORY_1, ENGAGEMENT_A, SUBJECT, TENANT_A
from tests.integration.db.support import Cluster, require_database

require_database()
pytestmark = pytest.mark.integration

AUDITOR_CONTEXT = TenantContext(
    TENANT_A,
    AuthMode.AUDITOR,
    perm_screening=True,
    engagement=Engagement(
        ENGAGEMENT_A, date(2026, 1, 1), date(2026, 3, 31), frozenset({"payment"})
    ),
)
_READ = text(
    "SELECT pg_backend_pid(), "
    + ", ".join(f"coalesce(current_setting('{k}', true), '')" for k in context.KEYS)
)


@pytest.fixture
async def pool(cluster: Cluster) -> AsyncIterator[AsyncEngine]:
    url = cluster.url("spa_app")
    target = password_target(url.set(password=None).render_as_string(), url.password)
    engine = runtime_engine(target, pool_size=1)
    try:
        yield engine
    finally:
        await engine.dispose()


async def _state(connection: AsyncConnection) -> tuple[int, list[str]]:
    row = (await connection.execute(_READ)).one()
    return row[0], list(row[1:])


async def _clean_checkout(engine: AsyncEngine) -> int:
    """Check out, prove every key is empty and no tenant row is visible; return the pid."""
    async with engine.connect() as connection:
        pid, values = await _state(connection)
        assert values == [""] * len(context.KEYS)
        visible = await connection.scalar(text("SELECT count(*) FROM spa.membership"))
        assert visible == 0
        await connection.rollback()
    return pid


async def _apply_and_read(connection: AsyncConnection) -> int:
    await connection.begin()
    await context.apply(connection, AUDITOR_CONTEXT)
    pid, values = await _state(connection)
    assert values[0] == str(TENANT_A) and values[1] == "auditor"
    assert await connection.scalar(text("SELECT count(*) FROM spa.membership")) > 0
    return pid


async def test_settings_end_with_a_commit(pool: AsyncEngine) -> None:
    async with pool.connect() as connection:
        pid = await _apply_and_read(connection)
        await connection.commit()
    assert await _clean_checkout(pool) == pid


async def test_settings_end_with_a_rollback(pool: AsyncEngine) -> None:
    async with pool.connect() as connection:
        pid = await _apply_and_read(connection)
        await connection.rollback()
    assert await _clean_checkout(pool) == pid


async def test_settings_end_after_a_cancelled_statement(pool: AsyncEngine) -> None:
    async with pool.connect() as connection:
        pid = await _apply_and_read(connection)
        await connection.execute(text("SET LOCAL statement_timeout = '50ms'"))
        with pytest.raises(DBAPIError) as caught:
            await connection.execute(text("SELECT pg_sleep(2)"))
        assert getattr(caught.value.orig, "sqlstate", None) == "57014"
        await connection.rollback()
    assert await _clean_checkout(pool) == pid


async def test_a_returned_connection_is_never_left_mid_transaction(pool: AsyncEngine) -> None:
    # Closing without commit or rollback: the pool's reset rolls back.
    async with pool.connect() as connection:
        pid = await _apply_and_read(connection)
    assert await _clean_checkout(pool) == pid


async def test_an_invalidated_connection_is_replaced(pool: AsyncEngine) -> None:
    async with pool.connect() as connection:
        pid = await _apply_and_read(connection)
        await connection.invalidate()
    assert await _clean_checkout(pool) != pid


async def test_a_task_cancelled_mid_query_leaks_nothing(pool: AsyncEngine) -> None:
    async def _stuck() -> None:
        async with pool.connect() as connection:
            await _apply_and_read(connection)
            await connection.execute(text("SELECT pg_sleep(5)"))

    task = asyncio.create_task(_stuck())
    await asyncio.sleep(0.5)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await _clean_checkout(pool)


async def test_each_apply_replaces_the_whole_context(pool: AsyncEngine) -> None:
    async with pool.connect() as connection:
        await connection.begin()
        await context.apply(connection, IdentityContext(SUBJECT, DIRECTORY_1))
        await context.apply(connection, AUDITOR_CONTEXT)
        _, values = await _state(connection)
        keyed = dict(zip(context.KEYS, values, strict=True))
        assert keyed["app.auth_oid"] == "" and keyed["app.auth_tid"] == ""
        await context.apply(connection, TenantContext(TENANT_A, AuthMode.MEMBER))
        _, values = await _state(connection)
        keyed = dict(zip(context.KEYS, values, strict=True))
        assert keyed["app.engagement_id"] == "" and keyed["app.perm_screening"] == "off"
        await connection.rollback()


async def test_apply_refuses_to_run_outside_a_transaction(pool: AsyncEngine) -> None:
    async with pool.connect() as connection:
        with pytest.raises(RuntimeError):
            await context.apply(connection, TenantContext(uuid4(), AuthMode.MEMBER))
