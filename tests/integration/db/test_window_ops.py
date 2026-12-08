"""The window's start and close steps, each refusing when an earlier step hasn't held.

Runs the real functions against a provisioned database: the migrator for transitions,
leases and obligations, the administrator for login fences and the session cut.
"""

import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.app.lifecycle import WindowState
from spa.db import window
from spa.db.auth import password_target
from spa.db.window import Probe, WindowOrderError
from spa.domain.ids import new_epoch
from tests.integration.db.seed import OUTBOX_A, OUTBOX_B, TENANT_A, TENANT_B
from tests.integration.db.support import Cluster, connect, require_database

require_database()
pytestmark = pytest.mark.integration

LOGINS = ("spa_app", "spa_worker", "spa_dispatcher", "spa_scanner")


async def _admin_sql(cluster: Cluster, *statements: str) -> None:
    async with connect(cluster, "admin") as admin:
        for statement in statements:
            await admin.exec_driver_sql(statement)
        await admin.commit()


async def _set(cluster: Cluster, state: str, epoch: UUID | None, seq: int) -> None:
    async with connect(cluster, "admin") as admin:
        await admin.execute(
            text("UPDATE spa.window_state SET state = :s, epoch = :e, seq = :q"),
            {"s": state, "e": epoch, "q": seq},
        )
        await admin.commit()


@pytest.fixture
async def fenced(cluster: Cluster) -> AsyncIterator[Cluster]:
    """Every runtime login fenced, the window CLOSED; everything restored afterwards."""
    await _set(cluster, "CLOSED", None, 0)
    await _admin_sql(cluster, *(f"ALTER ROLE {r} NOLOGIN" for r in LOGINS))
    yield cluster
    await _admin_sql(
        cluster,
        *(f"ALTER ROLE {r} LOGIN" for r in LOGINS),
        "ALTER ROLE spa_checkpoint NOLOGIN",
        "UPDATE spa.outbox SET lease_owner = NULL, lease_until = NULL",
    )
    await _set(cluster, "CLOSED", None, 0)


async def _logins(cluster: Cluster, roles: tuple[str, ...], enabled: bool) -> None:
    async with connect(cluster, "admin") as admin:
        await window.set_logins(admin, roles, enabled=enabled)


async def _advance(cluster: Cluster, target: WindowState, epoch: UUID) -> window.Window:
    async with connect(cluster, "spa_migrator") as migrator:
        return await window.advance(migrator, target, epoch)


async def _begin(cluster: Cluster, epoch: UUID) -> window.Window:
    async with connect(cluster, "spa_migrator") as migrator:
        return await window.begin_restore(migrator, epoch)


async def test_the_start_order_runs_to_open_and_resumes_without_a_second_epoch(
    fenced: Cluster,
) -> None:
    epoch = new_epoch()
    assert (await _begin(fenced, epoch)).state is WindowState.RESTORING
    # Re-run after an interruption: the same epoch resumes, nothing moves.
    assert (await _begin(fenced, epoch)).seq == 1
    await _logins(fenced, ("spa_worker", "spa_dispatcher"), enabled=True)
    opened = await _advance(fenced, WindowState.OPEN, epoch)
    assert (opened.state, opened.epoch, opened.seq) == (WindowState.OPEN, epoch, 2)
    assert (await _advance(fenced, WindowState.OPEN, epoch)).seq == 2  # resumable
    await _logins(fenced, ("spa_app",), enabled=True)


async def test_a_restore_never_begins_while_a_runtime_role_can_log_in(fenced: Cluster) -> None:
    await _admin_sql(fenced, "ALTER ROLE spa_worker LOGIN")
    with pytest.raises(WindowOrderError, match="spa_worker"):
        await _begin(fenced, new_epoch())


@pytest.mark.parametrize("role", ["spa_app", "spa_scanner", "spa_checkpoint"])
async def test_open_waits_until_only_the_startup_logins_are_enabled(
    fenced: Cluster, role: str
) -> None:
    epoch = new_epoch()
    await _begin(fenced, epoch)
    await _admin_sql(fenced, f"ALTER ROLE {role} LOGIN")
    with pytest.raises(WindowOrderError, match=role):
        await _advance(fenced, WindowState.OPEN, epoch)


async def test_the_scanner_is_never_unfenced(fenced: Cluster) -> None:
    with pytest.raises(WindowOrderError, match="spa_scanner"):
        await _logins(fenced, ("spa_scanner",), enabled=True)


async def test_closed_needs_the_cut_no_sessions_and_no_live_lease(fenced: Cluster) -> None:
    epoch = new_epoch()
    await _set(fenced, "CLOSING", epoch, 3)
    await _admin_sql(fenced, "ALTER ROLE spa_worker LOGIN")
    with pytest.raises(WindowOrderError, match="spa_worker"):
        await _advance(fenced, WindowState.CLOSED, epoch)

    await _admin_sql(
        fenced,
        "ALTER ROLE spa_worker NOLOGIN",
        f"UPDATE spa.outbox SET lease_owner = 'w', lease_until = clock_timestamp() + "
        f"interval '5 minutes' WHERE id = '{OUTBOX_B}'",
    )
    with pytest.raises(WindowOrderError, match="1 live lease"):
        await _advance(fenced, WindowState.CLOSED, epoch)

    await _admin_sql(fenced, "UPDATE spa.outbox SET lease_owner = NULL, lease_until = NULL")
    assert (await _advance(fenced, WindowState.CLOSED, epoch)).state is WindowState.CLOSED


async def test_closed_refuses_while_a_runtime_session_remains(fenced: Cluster) -> None:
    epoch = new_epoch()
    await _set(fenced, "CLOSING", epoch, 3)
    await _admin_sql(fenced, "ALTER ROLE spa_worker LOGIN")
    async with connect(fenced, "spa_worker") as worker:
        await worker.execute(text("SELECT 1"))
        await _admin_sql(fenced, "ALTER ROLE spa_worker NOLOGIN")
        # NOLOGIN alone doesn't end a session that is already open.
        with pytest.raises(WindowOrderError, match="session"):
            await _advance(fenced, WindowState.CLOSED, epoch)


async def test_the_cut_fences_terminates_and_proves_zero_sessions(fenced: Cluster) -> None:
    await _admin_sql(fenced, "ALTER ROLE spa_worker LOGIN", "ALTER ROLE spa_app LOGIN")
    engines = [
        create_async_engine(fenced.url(r), poolclass=NullPool) for r in ("spa_worker", "spa_app")
    ]
    worker = await engines[0].connect()
    app = await engines[1].connect()
    try:
        await worker.execute(text("SELECT 1"))
        await app.begin()
        await app.execute(text("SELECT 1"))  # an open transaction
        async with connect(fenced, "admin") as admin:
            remaining = await window.cut(admin, ("spa_app", "spa_worker"))
        assert remaining == {"spa_app": 0, "spa_worker": 0}
    finally:
        # Their server sessions are gone, so closing them can only report that.
        for connection in (worker, app):
            with contextlib.suppress(Exception):
                await connection.close()
        for engine in engines:
            await engine.dispose()
    async with connect(fenced, "admin") as admin:
        can_login = await admin.scalar(
            text(
                "SELECT bool_or(rolcanlogin) FROM pg_roles "
                "WHERE rolname IN ('spa_app', 'spa_worker')"
            )
        )
    assert can_login is False


async def _probe(cluster: Cluster, role: str) -> Probe:
    url = cluster.url(role)
    target = password_target(url.set(password=None).render_as_string(), url.password)
    return await window.probe_login(target)


async def test_a_fenced_identity_is_actually_denied_and_an_unfenced_one_is_not(
    fenced: Cluster,
) -> None:
    assert await _probe(fenced, "spa_worker") is Probe.DENIED
    await _admin_sql(fenced, "ALTER ROLE spa_worker LOGIN")
    assert await _probe(fenced, "spa_worker") is Probe.CONNECTED


async def test_reconcile_clears_every_tenants_leases(fenced: Cluster) -> None:
    await _admin_sql(
        fenced,
        "UPDATE spa.outbox SET lease_owner = 'w', lease_until = clock_timestamp() + "
        f"interval '5 minutes' WHERE id IN ('{OUTBOX_A}', '{OUTBOX_B}')",
    )
    async with connect(fenced, "spa_migrator") as migrator:
        assert await window.live_leases(migrator) == 2
        assert await window.reconcile(migrator) == 2
        assert await window.live_leases(migrator) == 0
    async with connect(fenced, "admin") as admin:
        leased = await admin.scalar(
            text(
                "SELECT count(*) FROM spa.outbox "
                "WHERE tenant_id IN (:a, :b) AND lease_owner IS NOT NULL"
            ),
            {"a": TENANT_A, "b": TENANT_B},
        )
    assert leased == 0


async def test_obligations_refuse_any_obligation_this_code_cannot_apply(
    fenced: Cluster, tmp_path: Path
) -> None:
    (tmp_path / "erasure-0001.json").write_text("{}")
    url = fenced.url("spa_migrator")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        with pytest.raises(WindowOrderError, match=r"erasure-0001\.json"):
            await window.apply_obligations(engine, tmp_path)
    finally:
        await engine.dispose()


async def test_obligations_dispose_of_due_staging_before_access(
    fenced: Cluster, tmp_path: Path
) -> None:
    url = fenced.url("spa_migrator")
    engine = create_async_engine(url, poolclass=NullPool)
    try:
        result = await window.apply_obligations(engine, tmp_path)
    finally:
        await engine.dispose()
    assert result.overdue == 0 and result.failed == 0


async def test_a_refusal_for_any_other_reason_proves_nothing(fenced: Cluster) -> None:
    url = fenced.url("spa_worker")
    target = password_target(url.set(password=None).render_as_string(), "not-the-password")
    assert await window.probe_login(target) is Probe.FAILED
