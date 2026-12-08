"""The checkpoint round trip on a real server, with a non-superuser administrator.

The administrator here is ``NOSUPERUSER CREATEDB CREATEROLE BYPASSRLS`` with ADMIN (not
SET or INHERIT) on the project roles, which is how PostgreSQL 16 leaves the role that
created them. That models Azure's administrator; it isn't Azure qualification, which
happens on the real server. The PostgreSQL client tools run inside the database
container (``SPA_TEST_PG_CONTAINER``), the same 16.x build as the server.
"""

import os
import secrets
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import make_url, text

from spa.db.auth import DatabaseTarget, password_target
from spa.db.checkpoint import CheckpointError, Manifest, PgTools, dump, restore, verify
from spa.db.roles import FUNCTION_OWNERS
from spa.domain.ids import new_epoch
from tests.integration.db.support import (
    ADMIN_URL,
    Cluster,
    connect,
    drop_database,
    recreate_database,
    require_database,
    run,
)

require_database()
pytestmark = pytest.mark.integration

ADMIN = "spa-test-admin"  # a name that needs quoting, as an Entra administrator's may
QUOTED = f'"{ADMIN}"'
RESTORED = "spa_restore_it"
OWNERS = ("spa_migrator", *FUNCTION_OWNERS)
KEYS = {"pseudonym": b"p" * 32, "envelope": b"e" * 32}


@pytest.fixture(scope="module")
def tools() -> PgTools:
    container = os.environ.get("SPA_TEST_PG_CONTAINER")
    if not container:
        if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
            raise RuntimeError("SPA_TEST_PG_CONTAINER is required in CI")
        pytest.skip("SPA_TEST_PG_CONTAINER not set")
    passed = ("PGPASSWORD", "PGSSLMODE", "PGSSLROOTCERT", "SPA_RESTORE_LIST")
    flags = [arg for name in passed for arg in ("-e", name)]
    return PgTools(("docker", "exec", "-i", *flags, container), ("127.0.0.1", 5432))


async def _superuser(cluster: Cluster, *statements: str, database: str | None = None) -> None:
    async with connect(cluster, "admin", database=database) as admin:
        for statement in statements:
            await admin.exec_driver_sql(statement)
        await admin.commit()


@pytest.fixture(scope="module")
def admin(cluster: Cluster) -> Iterator[DatabaseTarget]:
    password = secrets.token_urlsafe(24)
    run(
        _superuser(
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
    run(_superuser(cluster, f"DROP OWNED BY {QUOTED}", f"DROP ROLE {QUOTED}"))


def _target(cluster: Cluster, role: str) -> DatabaseTarget:
    url = cluster.url(role)
    return password_target(url.set(password=None).render_as_string(), url.password)


@pytest.fixture
async def closed(cluster: Cluster) -> AsyncIterator[UUID]:
    """The window CLOSED in a fresh epoch, the checkpoint role unfenced meanwhile."""
    epoch = new_epoch()
    await _superuser(
        cluster,
        f"UPDATE spa.window_state SET state = 'CLOSED', epoch = '{epoch}', seq = 4",
        "ALTER ROLE spa_checkpoint LOGIN",
    )
    yield epoch
    await _superuser(
        cluster,
        "ALTER ROLE spa_checkpoint NOLOGIN",
        "UPDATE spa.window_state SET state = 'CLOSED', epoch = NULL, seq = 0",
    )


async def _empty_restore_target(cluster: Cluster) -> None:
    await recreate_database(RESTORED)
    await _superuser(cluster, f"ALTER DATABASE {RESTORED} OWNER TO {QUOTED}")


async def _dump(cluster: Cluster, epoch: UUID, out: Path, tools: PgTools) -> Manifest:
    return await dump(_target(cluster, "spa_checkpoint"), out, epoch, new_epoch(), KEYS, tools)


async def test_a_checkpoint_round_trips_every_tenant_and_every_grant(
    cluster: Cluster, closed: UUID, admin: DatabaseTarget, tools: PgTools, tmp_path: Path
) -> None:
    archive = tmp_path / "a.dump"
    manifest = await _dump(cluster, closed, archive, tools)
    assert manifest.counts["spa.outbox"] == 2  # both seeded tenants' rows
    assert manifest.counts["spa.window_state"] == 1
    assert manifest.size == archive.stat().st_size

    await _empty_restore_target(cluster)
    await restore(admin, RESTORED, archive, manifest, KEYS, tools)
    await verify(_target(cluster, "spa_checkpoint"), RESTORED, manifest)

    async with connect(cluster, "admin", database=RESTORED) as connection:
        state = (await connection.execute(text("SELECT state, epoch FROM spa.window_state"))).one()
        held = await connection.scalar(
            text(
                "SELECT count(*) FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid "
                "WHERE m.member = CAST(quote_ident(CAST(:a AS text)) AS regrole) "
                "AND (m.set_option OR m.inherit_option)"
            ),
            {"a": ADMIN},
        )
    assert (state.state, state.epoch) == ("CLOSED", closed)
    assert held == 0, "the administrator kept a temporary membership"


async def test_a_role_subject_to_row_level_security_gets_an_error_not_a_partial_dump(
    cluster: Cluster, closed: UUID, tools: PgTools, tmp_path: Path
) -> None:
    archive = tmp_path / "m.dump"
    with pytest.raises(CheckpointError, match="spa_checkpoint"):
        await dump(_target(cluster, "spa_migrator"), archive, closed, new_epoch(), KEYS, tools)
    assert not archive.exists()


async def test_pg_dump_itself_refuses_a_row_filtered_dump(
    cluster: Cluster, tools: PgTools, tmp_path: Path
) -> None:
    from spa.db.checkpoint import _run_dump

    archive = tmp_path / "rls.dump"
    with pytest.raises(CheckpointError, match="row-level security"):
        await _run_dump(_target(cluster, "spa_migrator"), archive, None, tools)
    assert not archive.exists()


@pytest.mark.parametrize("state", ["OPEN", "CLOSING"])
async def test_the_dump_refuses_unless_the_window_is_closed(
    cluster: Cluster, closed: UUID, tools: PgTools, tmp_path: Path, state: str
) -> None:
    await _superuser(cluster, f"UPDATE spa.window_state SET state = '{state}'")
    with pytest.raises(CheckpointError, match="CLOSED"):
        await _dump(cluster, closed, tmp_path / "x.dump", tools)


async def test_the_dump_refuses_another_epoch(
    cluster: Cluster, closed: UUID, tools: PgTools, tmp_path: Path
) -> None:
    with pytest.raises(CheckpointError, match="CLOSED"):
        await _dump(cluster, new_epoch(), tmp_path / "x.dump", tools)


async def test_an_existing_archive_is_kept_never_replaced(
    cluster: Cluster, closed: UUID, tools: PgTools, tmp_path: Path
) -> None:
    archive = tmp_path / "accepted.dump"
    archive.write_bytes(b"the previous accepted copy")
    with pytest.raises(CheckpointError, match="already exists"):
        await _dump(cluster, closed, archive, tools)
    assert archive.read_bytes() == b"the previous accepted copy"


@pytest.fixture
async def checkpoint(
    cluster: Cluster, closed: UUID, tools: PgTools, tmp_path: Path
) -> tuple[Path, Manifest]:
    archive = tmp_path / "c.dump"
    return archive, await _dump(cluster, closed, archive, tools)


async def test_a_changed_archive_is_refused_before_anything_is_restored(
    cluster: Cluster, checkpoint: tuple[Path, Manifest], admin: DatabaseTarget, tools: PgTools
) -> None:
    archive, manifest = checkpoint
    data = bytearray(archive.read_bytes())
    data[len(data) // 2] ^= 0xFF
    archive.write_bytes(bytes(data))
    await _empty_restore_target(cluster)
    with pytest.raises(CheckpointError, match="doesn't match"):
        await restore(admin, RESTORED, archive, manifest, KEYS, tools)


async def test_different_keys_refuse_the_restore(
    cluster: Cluster, checkpoint: tuple[Path, Manifest], admin: DatabaseTarget, tools: PgTools
) -> None:
    archive, manifest = checkpoint
    await _empty_restore_target(cluster)
    other = {**KEYS, "envelope": b"x" * 32}
    with pytest.raises(CheckpointError, match="keys"):
        await restore(admin, RESTORED, archive, manifest, other, tools)


async def test_a_database_that_isnt_empty_is_refused(
    cluster: Cluster, checkpoint: tuple[Path, Manifest], admin: DatabaseTarget, tools: PgTools
) -> None:
    archive, manifest = checkpoint
    await _empty_restore_target(cluster)
    await restore(admin, RESTORED, archive, manifest, KEYS, tools)
    with pytest.raises(CheckpointError, match="isn't empty"):
        await restore(admin, RESTORED, archive, manifest, KEYS, tools)


@pytest.mark.parametrize(
    ("damage", "message"),
    [
        ("REVOKE SELECT ON spa.outbox FROM spa_dispatcher", "grants"),
        ("DELETE FROM spa.processed_event", "row counts differ"),
        ("ALTER TABLE spa.outbox NO FORCE ROW LEVEL SECURITY", "row-level security"),
        ("DROP POLICY tenant_isolation ON spa.engagement", "grants, policies"),
        (
            "UPDATE spa.outbox SET lease_owner = 'w', lease_until = now() + interval '1 hour'",
            "outbox state differs",
        ),
    ],
)
async def test_verification_finds_what_a_restore_lost(
    cluster: Cluster,
    checkpoint: tuple[Path, Manifest],
    admin: DatabaseTarget,
    tools: PgTools,
    damage: str,
    message: str,
) -> None:
    archive, manifest = checkpoint
    await _empty_restore_target(cluster)
    await restore(admin, RESTORED, archive, manifest, KEYS, tools)
    await _superuser(cluster, damage, database=RESTORED)
    with pytest.raises(CheckpointError, match=message):
        await verify(_target(cluster, "spa_checkpoint"), RESTORED, manifest)


async def test_the_administrator_provisions_a_new_database_and_keeps_no_membership(
    cluster: Cluster, admin: DatabaseTarget
) -> None:
    from sqlalchemy.ext.asyncio import create_async_engine
    from sqlalchemy.pool import NullPool

    from spa.db.provision import provision

    await _empty_restore_target(cluster)
    engine = create_async_engine(admin.url.set(database=RESTORED), poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await provision(connection, {})
            owners = (
                await connection.execute(
                    text(
                        "SELECT nspname, pg_get_userbyid(nspowner) FROM pg_namespace "
                        "WHERE nspname IN ('spa', 'auth') ORDER BY 1"
                    )
                )
            ).all()
            can_set = await connection.scalar(
                text("SELECT pg_has_role(current_user, 'spa_migrator', 'SET')")
            )
    finally:
        await engine.dispose()
    assert [tuple(o) for o in owners] == [("auth", "spa_migrator"), ("spa", "spa_migrator")]
    assert can_set is False


def test_tool_errors_never_carry_row_values() -> None:
    from spa.db.checkpoint import _first_error

    stderr = (
        b'pg_restore: error: COPY failed for table "payment": ERROR:  invalid input syntax '
        b'for type numeric: "12,34" (Key (id)=(secret-row))\n'
        b"DETAIL:  Key (id)=(secret-row) already exists.\n"
    )
    message = _first_error(stderr)
    assert "12,34" not in message and "secret-row" not in message
    assert message.startswith("pg_restore: error: COPY failed")
