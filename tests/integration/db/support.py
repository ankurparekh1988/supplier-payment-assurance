"""A provisioned, migrated test database, and connections as each real login role.

SPA_TEST_DATABASE_URL names an administrator on a disposable PostgreSQL 16 cluster.
The suite creates its own databases, provisions the cluster roles with random
passwords for this run, and migrates as ``spa_migrator`` through the real CLI.
Roles are cluster-wide: never point this at a cluster you care about.
"""

import asyncio
import os
import secrets
import subprocess
import sys
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db import context
from spa.db.provision import provision

ADMIN_URL = os.environ.get("SPA_TEST_DATABASE_URL", "")
LOGINS = ("spa_migrator", "spa_app", "spa_worker", "spa_scanner", "spa_dispatcher")


def require_database() -> None:
    """Skip, or fail in CI, when no test database is configured."""
    if ADMIN_URL:
        return
    if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
        raise RuntimeError("SPA_TEST_DATABASE_URL is required when SPA_REQUIRE_INTEGRATION=1")
    pytest.skip("SPA_TEST_DATABASE_URL not set", allow_module_level=True)


@dataclass(frozen=True)
class Cluster:
    """Where the test database lives and how each role logs in."""

    database: str
    passwords: dict[str, str]

    def admin_url(self, database: str | None = None) -> URL:
        return make_url(ADMIN_URL).set(database=database or self.database)

    def url(self, role: str, database: str | None = None) -> URL:
        return make_url(ADMIN_URL).set(
            username=role, password=self.passwords[role], database=database or self.database
        )


def new_passwords() -> dict[str, str]:
    return {role: secrets.token_urlsafe(24) for role in LOGINS}


async def recreate_database(name: str) -> None:
    engine = create_async_engine(
        make_url(ADMIN_URL), poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with engine.connect() as connection:
            await connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
            await connection.exec_driver_sql(f"CREATE DATABASE {name}")
    finally:
        await engine.dispose()


async def provision_database(cluster: Cluster, database: str) -> None:
    engine = create_async_engine(
        cluster.admin_url(database), poolclass=NullPool, hide_parameters=True
    )
    try:
        async with engine.begin() as connection:
            await provision(connection, cluster.passwords)
    finally:
        await engine.dispose()


def migrate(
    cluster: Cluster, *args: str, database: str | None = None, role: str = "spa_migrator"
) -> subprocess.CompletedProcess[str]:
    """Run the real migration CLI with only the migrator's credentials in its env."""
    url = cluster.url(role, database)
    env = {key: value for key, value in os.environ.items() if not key.startswith("SPA_")} | {
        "SPA_MIGRATOR_DATABASE_URL": url.set(password=None).render_as_string(),
        "SPA_MIGRATOR_DATABASE_PASSWORD": cluster.passwords[role],
    }
    return subprocess.run(  # noqa: S603 - fixed interpreter and module
        [sys.executable, "-m", "spa.db.migrate", *args],
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )


@asynccontextmanager
async def connect(
    cluster: Cluster, role: str, *, database: str | None = None
) -> AsyncIterator[AsyncConnection]:
    """A real login as ``role`` (or the administrator), outside any transaction."""
    url = cluster.admin_url(database) if role == "admin" else cluster.url(role, database)
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            yield connection
    finally:
        await engine.dispose()


@asynccontextmanager
async def transaction(
    cluster: Cluster,
    role: str,
    ctx: context.IdentityContext | context.TenantContext | None = None,
) -> AsyncIterator[AsyncConnection]:
    """A transaction as ``role`` with an optional context, always rolled back."""
    async with connect(cluster, role) as connection:
        await connection.begin()
        if ctx is not None:
            await context.apply(connection, ctx)
        try:
            yield connection
        finally:
            await connection.rollback()


def sqlstate(exc: BaseException) -> str | None:
    """The PostgreSQL SQLSTATE behind a SQLAlchemy error."""
    orig = getattr(exc, "orig", None)
    return getattr(orig, "sqlstate", None) or getattr(orig, "pgcode", None)


async def expect_error(
    action: Callable[[], Awaitable[Any]], state: str, match: str | None = None
) -> DBAPIError:
    """Run ``action`` and require a database error with this SQLSTATE."""
    with pytest.raises(DBAPIError) as caught:
        await action()
    assert sqlstate(caught.value) == state, caught.value
    if match is not None:
        assert match in str(caught.value), caught.value
    return caught.value


async def rows(connection: AsyncConnection, sql: str, **params: Any) -> list[Any]:
    """Run a query inside a savepoint, so a failure leaves the transaction usable."""
    async with connection.begin_nested():
        result = await connection.execute(text(sql), params)
        return list(result.all()) if result.returns_rows else []


def run(coro: Awaitable[Any]) -> Any:
    """Run setup code from a synchronous, session-scoped fixture."""
    return asyncio.run(coro)  # type: ignore[arg-type]
