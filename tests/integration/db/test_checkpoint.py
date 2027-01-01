"""The checkpoint round trip on a real server, with a non-superuser administrator.

The administrator and the tools are set up in ``checkpoint_env``.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db import checkpoint as checkpoint_module
from spa.db.auth import DatabaseTarget
from spa.db.checkpoint import CheckpointError, Manifest, PgTools, dump, restore, verify
from spa.db.qualify import qualify
from spa.db.roles import FUNCTION_OWNERS, SCHEMAS
from spa.domain.ids import new_epoch
from tests.integration.db.checkpoint_env import (
    ADMIN,
    KEYS,
    QUOTED,
    RESTORED,
    checkpoint_admin,  # noqa: F401 - fixture
    pg_tools,  # noqa: F401 - fixture
    window_closed,
)
from tests.integration.db.checkpoint_env import superuser as _superuser
from tests.integration.db.checkpoint_env import target as _target
from tests.integration.db.support import Cluster, connect, recreate_database, require_database

require_database()
pytestmark = pytest.mark.integration


@pytest.fixture
async def closed(cluster: Cluster) -> AsyncIterator[UUID]:
    """The window CLOSED in a fresh epoch: runtime logins fenced, the checkpoint role not."""
    async with window_closed(cluster) as epoch:
        yield epoch
    await _superuser(cluster, "UPDATE spa.window_state SET state = 'CLOSED', epoch = NULL, seq = 0")


async def _empty_restore_target(cluster: Cluster) -> None:
    await recreate_database(RESTORED)
    await _superuser(cluster, f"ALTER DATABASE {RESTORED} OWNER TO {QUOTED}")


async def _catalog(cluster: Cluster, database: str | None = None) -> list[str]:
    """The catalog lines the fingerprint hashes, so a difference is named, not just hashed."""
    async with connect(cluster, "admin", database=database) as connection, connection.begin():
        await connection.execute(text("SELECT set_config('search_path', 'pg_catalog', true)"))
        found = await connection.execute(checkpoint_module._CATALOG, {"s": list(SCHEMAS)})
        return sorted(found.scalars().all())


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
    assert await _catalog(cluster, RESTORED) == await _catalog(cluster)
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


_MEMBERSHIPS = (
    "SELECT r.rolname, g.rolname, m.admin_option, m.inherit_option, m.set_option "
    "FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid "
    "JOIN pg_roles g ON g.oid = m.grantor "
    "WHERE m.member = CAST(quote_ident(CAST(:a AS text)) AS regrole) ORDER BY 1, 2"
)


async def _administrator_grants(cluster: Cluster) -> list[tuple[object, ...]]:
    async with connect(cluster, "admin") as connection:
        return [tuple(r) for r in await connection.execute(text(_MEMBERSHIPS), {"a": ADMIN})]


async def test_the_administrators_own_grants_are_exactly_as_before_a_restore(
    cluster: Cluster, checkpoint: tuple[Path, Manifest], admin: DatabaseTarget, tools: PgTools
) -> None:
    archive, manifest = checkpoint
    before = await _administrator_grants(cluster)
    assert before and all(r[2] and not r[3] and not r[4] for r in before)  # ADMIN only
    await _empty_restore_target(cluster)
    await restore(admin, RESTORED, archive, manifest, KEYS, tools)
    assert await _administrator_grants(cluster) == before


async def test_a_lost_connection_mid_restore_still_gives_every_membership_back(
    cluster: Cluster,
    checkpoint: tuple[Path, Manifest],
    admin: DatabaseTarget,
    tools: PgTools,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, manifest = checkpoint
    before = await _administrator_grants(cluster)

    async def dropped(connection: AsyncConnection, *_: object) -> None:
        # The owners got their schema rights, then the server dropped this connection.
        await checkpoint_module._as(connection, "spa_migrator", checkpoint_module._SCHEMA_RIGHTS)
        async with connection.begin():  # as the restore does: no transaction left open
            pid = await connection.scalar(text("SELECT pg_backend_pid()"))
        await _superuser(cluster, f"SELECT pg_terminate_backend({pid})")
        raise CheckpointError("pg_restore failed: simulated")

    monkeypatch.setattr(checkpoint_module, "_restore_archive", dropped)
    await _empty_restore_target(cluster)
    with pytest.raises(CheckpointError, match="simulated"):
        await restore(admin, RESTORED, archive, manifest, KEYS, tools)
    assert await _administrator_grants(cluster) == before
    async with connect(cluster, "admin", database=RESTORED) as connection:
        create = await connection.scalar(
            text(
                "SELECT bool_or(has_schema_privilege(o, 'spa', 'CREATE')) "
                "FROM unnest(CAST(:o AS text[])) o"
            ),
            {"o": list(FUNCTION_OWNERS)},
        )
    assert create is False, "an owner kept its temporary schema rights"


async def test_a_membership_that_cant_be_given_back_is_reported_and_blocks_opening(
    cluster: Cluster,
    checkpoint: tuple[Path, Manifest],
    admin: DatabaseTarget,
    tools: PgTools,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    archive, manifest = checkpoint
    revoke = checkpoint_module._revoke_owners

    async def unreachable(_: AsyncConnection) -> None:
        raise OSError("server unreachable")

    monkeypatch.setattr(checkpoint_module, "_revoke_owners", unreachable)
    await _empty_restore_target(cluster)
    try:
        with pytest.raises(CheckpointError, match="temporary memberships may remain"):
            await restore(admin, RESTORED, archive, manifest, KEYS, tools)
        async with connect(cluster, "admin") as connection:
            problems = await qualify(connection, frozenset())
        assert any(f"{ADMIN} in spa_migrator" in p for p in problems), problems
    finally:
        # The operator's remediation: the administrator gives them back itself.
        engine = create_async_engine(
            admin.url, connect_args=dict(admin.connect_args), poolclass=NullPool
        )
        try:
            async with engine.connect() as connection:
                await revoke(connection)
        finally:
            await engine.dispose()


async def test_the_restore_never_runs_while_a_runtime_login_can_log_in(
    cluster: Cluster, checkpoint: tuple[Path, Manifest], admin: DatabaseTarget, tools: PgTools
) -> None:
    archive, manifest = checkpoint
    before = await _administrator_grants(cluster)
    await _superuser(cluster, "ALTER ROLE spa_worker LOGIN")
    await _empty_restore_target(cluster)
    with pytest.raises(CheckpointError, match="spa_worker can log in"):
        await restore(admin, RESTORED, archive, manifest, KEYS, tools)
    assert await _administrator_grants(cluster) == before


async def test_verification_runs_only_as_the_checkpoint_role(
    cluster: Cluster, checkpoint: tuple[Path, Manifest]
) -> None:
    _, manifest = checkpoint
    with pytest.raises(CheckpointError, match="spa_checkpoint"):
        await verify(_target(cluster, "spa_migrator"), "spa", manifest)
