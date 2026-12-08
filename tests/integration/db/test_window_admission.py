"""Admission inside every runtime transaction, when window state comes from the database.

Both places a runtime transaction begins (``outbox.bounded`` and the identity store's
transaction) ask ``spa.window_admit`` first. Locally, with ``local-open``, nothing is
asked, so local behaviour is unchanged.
"""

from collections.abc import AsyncIterator
from uuid import UUID

import pytest
from sqlalchemy import text

from spa.app.lifecycle import WindowClosedError, WindowState
from spa.db.auth import password_target
from spa.db.auth_store import PostgresAuthStore
from spa.db.engine import runtime_engine
from spa.db.outbox import bounded
from spa.db.window_state import Admission, DatabaseWindow
from spa.domain.ids import new_epoch
from tests.integration.db.support import Cluster, connect, require_database

require_database()
pytestmark = pytest.mark.integration


async def _set(cluster: Cluster, state: str, epoch: UUID | None, seq: int) -> None:
    async with connect(cluster, "admin") as admin:
        await admin.execute(
            text("UPDATE spa.window_state SET state = :s, epoch = :e, seq = :q"),
            {"s": state, "e": epoch, "q": seq},
        )
        await admin.commit()


@pytest.fixture
async def window(cluster: Cluster) -> AsyncIterator[Cluster]:
    await _set(cluster, "CLOSED", None, 0)
    yield cluster
    await _set(cluster, "CLOSED", None, 0)


def _engine(cluster: Cluster, role: str, admission: Admission | None):  # type: ignore[no-untyped-def]
    url = cluster.url(role)
    target = password_target(url.set(password=None).render_as_string(), url.password)
    return runtime_engine(target, pool_size=1, admission=admission)


async def _bounded_select(cluster: Cluster, role: str, admission: Admission | None) -> int:
    engine = _engine(cluster, role, admission)
    try:
        async with bounded(engine) as connection:
            return int(await connection.scalar(text("SELECT 1")))
    finally:
        await engine.dispose()


@pytest.mark.parametrize("state", ["RESTORING", "CLOSING", "CLOSED"])
async def test_a_runtime_transaction_is_refused_unless_open(window: Cluster, state: str) -> None:
    await _set(window, state, new_epoch(), 3)
    with pytest.raises(WindowClosedError, match=state):
        await _bounded_select(window, "spa_worker", Admission.NORMAL)


async def test_an_open_window_admits_the_transaction(window: Cluster) -> None:
    await _set(window, "OPEN", new_epoch(), 2)
    assert await _bounded_select(window, "spa_worker", Admission.NORMAL) == 1


async def test_a_startup_dispatcher_is_admitted_while_restoring(window: Cluster) -> None:
    await _set(window, "RESTORING", new_epoch(), 1)
    assert await _bounded_select(window, "spa_dispatcher", Admission.STARTUP) == 1


async def test_without_database_admission_nothing_is_asked(window: Cluster) -> None:
    # Local development: the state row says CLOSED, and the transaction still runs.
    assert await _bounded_select(window, "spa_worker", None) == 1


@pytest.mark.parametrize("state", ["RESTORING", "CLOSING"])
async def test_the_identity_store_is_refused_unless_open(window: Cluster, state: str) -> None:
    await _set(window, state, new_epoch(), 3)
    engine = _engine(window, "spa_app", Admission.NORMAL)
    try:
        with pytest.raises(WindowClosedError, match=state):
            async with PostgresAuthStore(engine).transaction():
                pass
    finally:
        await engine.dispose()


@pytest.mark.parametrize("state", list(WindowState))
async def test_the_gate_reads_the_state_from_the_database(
    window: Cluster, state: WindowState
) -> None:
    await _set(window, state.value, new_epoch(), 3)
    engine = _engine(window, "spa_worker", None)
    try:
        assert await DatabaseWindow(engine).current() is state
    finally:
        await engine.dispose()


async def test_the_gate_fails_closed_when_the_state_is_unreadable(window: Cluster) -> None:
    # The checkpoint role is fenced (NOLOGIN), so this engine can't even connect.
    engine = _engine(window, "spa_checkpoint", None)
    try:
        with pytest.raises(Exception):  # noqa: B017 - any failure; the gate treats it as closed
            await DatabaseWindow(engine).current()
    finally:
        await engine.dispose()


async def test_waiting_behind_a_pending_transition_reads_as_closed(window: Cluster) -> None:
    # A transition holds the window lock: an admission that times out waiting for it is
    # a refused window, not a database error.
    await _set(window, "OPEN", new_epoch(), 2)
    async with connect(window, "admin") as admin:
        await admin.begin()
        await admin.execute(text("SELECT pg_advisory_xact_lock(-7867086967871664290)"))
        with pytest.raises(WindowClosedError, match="transition"):
            await _bounded_select(window, "spa_worker", Admission.NORMAL)
        await admin.rollback()
