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
from dataclasses import dataclass, field
from typing import Any

import pytest
from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db import context
from spa.db.provision import provision

ADMIN_URL = os.environ.get("SPA_TEST_DATABASE_URL", "")
LOGINS = (
    "spa_migrator",
    "spa_app",
    "spa_worker",
    "spa_scanner",
    "spa_dispatcher",
    "spa_checkpoint",
)
TEST_DATABASES = frozenset(
    {
        "spa_rls_it",
        "spa_migrate_it",
        "spa_provision_it",
        "spa_auth_it",
        "spa_outbox_it",
        "spa_ingest_it",
        "spa_restore_it",
    }
)
_SYSTEM_DATABASES = frozenset({"postgres", "template0", "template1"})
_LOOPBACK = frozenset({"127.0.0.1", "localhost", "::1"})


def target_problem(url: str, opted_in: str | None) -> str | None:
    """Why this connection target must not be used for destructive tests, or None.

    Checked before any connection is opened. The suite drops and recreates databases and
    resets cluster-wide role passwords, so it runs only on an explicitly disposable,
    loopback cluster. Query parameters are refused outright: the driver lets them
    override the host in the URL's authority (``?host=...``), and a test URL needs none.
    """
    if opted_in != "1":
        return "set SPA_TEST_CLUSTER_DISPOSABLE=1 to confirm the cluster is disposable"
    parsed = make_url(url)
    if parsed.query:
        return f"refusing URL query parameters ({', '.join(sorted(parsed.query))})"
    if parsed.host not in _LOOPBACK:
        return f"refusing a non-loopback host ({parsed.host})"
    return None


def inventory_problem(url: str, databases: set[str]) -> str | None:
    """Why a cluster holding these databases isn't disposable, or None if it may be."""
    expected = _SYSTEM_DATABASES | TEST_DATABASES | {make_url(url).database or ""}
    if others := sorted(databases - expected):
        return f"cluster holds other databases {others}; use a disposable cluster"
    return None


async def require_disposable_cluster() -> None:
    """Fail before any destructive setup unless the cluster is clearly disposable.

    The opt-in and target are validated before connecting; the database inventory is
    read only after that.
    """
    if problem := target_problem(ADMIN_URL, os.environ.get("SPA_TEST_CLUSTER_DISPOSABLE")):
        pytest.fail(f"database integration tests refused: {problem}", pytrace=False)
    engine = create_async_engine(make_url(ADMIN_URL), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            names = {
                n for (n,) in await connection.execute(text("SELECT datname FROM pg_database"))
            }
    finally:
        await engine.dispose()
    if problem := inventory_problem(ADMIN_URL, names):
        pytest.fail(f"database integration tests refused: {problem}", pytrace=False)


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
    passwords: dict[str, str] = field(repr=False)  # a failing test prints its fixtures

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


async def drop_database(name: str) -> None:
    engine = create_async_engine(
        make_url(ADMIN_URL), poolclass=NullPool, isolation_level="AUTOCOMMIT"
    )
    try:
        async with engine.connect() as connection:
            await connection.exec_driver_sql(f"DROP DATABASE IF EXISTS {name} WITH (FORCE)")
    finally:
        await engine.dispose()


async def provision_database(cluster: Cluster, database: str) -> None:
    engine = create_async_engine(
        cluster.admin_url(database), poolclass=NullPool, hide_parameters=True
    )
    try:
        async with engine.begin() as connection:
            await provision(connection, cluster.passwords)
            # Provisioning accepts a fenced login (the hosted window fences them); a run
            # interrupted mid-test may have left one fenced, so start from the local norm.
            for role in LOGINS:
                login = "NOLOGIN" if role == "spa_checkpoint" else "LOGIN"
                await connection.exec_driver_sql(f"ALTER ROLE {role} {login}")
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
