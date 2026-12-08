"""Shared setup for the checkpoint tests: a non-superuser administrator and the PG tools.

The administrator is ``NOSUPERUSER CREATEDB CREATEROLE BYPASSRLS`` with ADMIN (not SET or
INHERIT) on the project roles, which is how PostgreSQL 16 leaves the role that created
them. That models Azure's administrator; it isn't Azure qualification, which happens on
the real server. The client tools run inside the database container
(``SPA_TEST_PG_CONTAINER``), the same 16.x build as the server.
"""

import os
import secrets
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from uuid import UUID

import pytest
from sqlalchemy import make_url

from spa.db.auth import DatabaseTarget, password_target
from spa.db.checkpoint import PgTools
from spa.db.roles import FUNCTION_OWNERS, RUNTIME_LOGINS
from spa.domain.ids import new_epoch
from tests.integration.db.support import ADMIN_URL, Cluster, connect, drop_database, run

ADMIN = "spa-test-admin"  # a name that needs quoting, as an Entra administrator's may
QUOTED = f'"{ADMIN}"'
RESTORED = "spa_restore_it"
OWNERS = ("spa_migrator", *FUNCTION_OWNERS)
KEYS = {"pseudonym": b"p" * 32, "envelope": b"e" * 32}


@pytest.fixture(name="tools", scope="module")
def pg_tools() -> PgTools:
    container = os.environ.get("SPA_TEST_PG_CONTAINER")
    if not container:
        if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
            raise RuntimeError("SPA_TEST_PG_CONTAINER is required in CI")
        pytest.skip("SPA_TEST_PG_CONTAINER not set")
    passed = ("PGPASSWORD", "PGSSLMODE", "PGSSLROOTCERT", "SPA_RESTORE_LIST")
    flags = [arg for name in passed for arg in ("-e", name)]
    return PgTools(("docker", "exec", "-i", *flags, container), ("127.0.0.1", 5432))


async def superuser(cluster: Cluster, *statements: str, database: str | None = None) -> None:
    """Run statements as the cluster's superuser, committed."""
    async with connect(cluster, "admin", database=database) as admin:
        for statement in statements:
            await admin.exec_driver_sql(statement)
        await admin.commit()


@pytest.fixture(name="admin", scope="module")
def checkpoint_admin(cluster: Cluster) -> Iterator[DatabaseTarget]:
    """The non-superuser administrator; dropped (with the restore target) afterwards."""
    password = secrets.token_urlsafe(24)
    run(
        superuser(
            cluster,
            f"DROP ROLE IF EXISTS {QUOTED}",
            f"CREATE ROLE {QUOTED} LOGIN NOSUPERUSER CREATEDB CREATEROLE BYPASSRLS "
            f"PASSWORD '{password}'",
            f"GRANT {', '.join(OWNERS)} TO {QUOTED} WITH ADMIN TRUE, INHERIT FALSE, SET FALSE",
        )
    )
    url = make_url(ADMIN_URL).set(username=ADMIN, password=None)
    yield password_target(url.render_as_string(), password)
    run(drop_database(RESTORED))
    run(superuser(cluster, f"DROP OWNED BY {QUOTED}", f"DROP ROLE {QUOTED}"))


def target(cluster: Cluster, role: str, database: str | None = None) -> DatabaseTarget:
    """A project role's password target."""
    url = cluster.url(role, database)
    return password_target(url.set(password=None).render_as_string(), url.password)


@asynccontextmanager
async def window_closed(cluster: Cluster, database: str | None = None) -> AsyncIterator[UUID]:
    """CLOSED in a fresh epoch, runtime logins fenced and the checkpoint role not."""
    epoch = new_epoch()
    await superuser(
        cluster,
        f"UPDATE spa.window_state SET state = 'CLOSED', epoch = '{epoch}', seq = 4",
        database=database,
    )
    await superuser(
        cluster,
        "ALTER ROLE spa_checkpoint LOGIN",
        *(f"ALTER ROLE {role} NOLOGIN" for role in RUNTIME_LOGINS),
    )
    try:
        yield epoch
    finally:
        await superuser(
            cluster,
            "ALTER ROLE spa_checkpoint NOLOGIN",
            *(f"ALTER ROLE {role} LOGIN" for role in RUNTIME_LOGINS),
        )
