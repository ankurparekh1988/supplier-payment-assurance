"""The hosted window's state: forward-only transitions, epochs, and transactional admission.

The state row changes only through ``spa.window_transition`` (the migrator), as a
compare-and-set on ``seq`` under an exclusive advisory lock. Every write transaction that
asks ``spa.window_admit`` holds the same lock shared, so a transition to CLOSING waits for
writers already admitted, and nothing is admitted after it commits.
"""

import asyncio
from collections.abc import AsyncIterator
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.domain.ids import new_epoch
from tests.integration.db.support import Cluster, connect, expect_error, require_database

require_database()
pytestmark = pytest.mark.integration

RUNTIME = ("spa_app", "spa_worker", "spa_dispatcher")
_TRANSITION = text("SELECT spa.window_transition(:seq, :target, :epoch)")


async def _set(cluster: Cluster, state: str, epoch: UUID | None, seq: int) -> None:
    async with connect(cluster, "admin") as admin:
        await admin.execute(
            text("UPDATE spa.window_state SET state = :s, epoch = :e, seq = :q"),
            {"s": state, "e": epoch, "q": seq},
        )
        await admin.commit()


@pytest.fixture
async def window(cluster: Cluster) -> AsyncIterator[Cluster]:
    """Each test starts CLOSED before any window; the shared database is left CLOSED."""
    await _set(cluster, "CLOSED", None, 0)
    yield cluster
    await _set(cluster, "CLOSED", None, 0)


async def _state(connection: AsyncConnection) -> tuple[str, UUID | None, int]:
    # Runtime roles may read exactly these three columns.
    row = (await connection.execute(text("SELECT state, epoch, seq FROM spa.window_state"))).one()
    return row.state, row.epoch, row.seq


async def _transition(cluster: Cluster, seq: int, target: str, epoch: UUID | None) -> int:
    async with connect(cluster, "spa_migrator") as migrator:
        result = await migrator.scalar(_TRANSITION, {"seq": seq, "target": target, "epoch": epoch})
        await migrator.commit()
    return int(result)


async def test_a_window_goes_round_the_four_states_with_one_epoch(window: Cluster) -> None:
    epoch = new_epoch()
    assert await _transition(window, 0, "RESTORING", epoch) == 1
    assert await _transition(window, 1, "OPEN", epoch) == 2
    assert await _transition(window, 2, "CLOSING", epoch) == 3
    assert await _transition(window, 3, "CLOSED", epoch) == 4
    async with connect(window, "spa_app") as app:
        assert await _state(app) == ("CLOSED", epoch, 4)
    async with connect(window, "admin") as admin:
        assert await admin.scalar(text("SELECT changed_by FROM spa.window_state")) == "spa_migrator"


async def test_the_next_window_gets_a_new_epoch(window: Cluster) -> None:
    first = new_epoch()
    await asyncio.sleep(0.002)  # a later millisecond: the next window's epoch sorts after
    second = new_epoch()
    await _set(window, "CLOSED", first, 4)
    assert await _transition(window, 4, "RESTORING", second) == 5
    await expect_error(lambda: _transition(window, 5, "OPEN", first), "SPA02", "epoch")


async def test_an_interrupted_restore_resumes_with_the_same_epoch_only(window: Cluster) -> None:
    epoch = new_epoch()
    await _transition(window, 0, "RESTORING", epoch)
    # A re-run of window start: same epoch, no new transition.
    assert await _transition(window, 1, "RESTORING", epoch) == 1
    await expect_error(lambda: _transition(window, 1, "RESTORING", new_epoch()), "SPA02", "epoch")


@pytest.mark.parametrize("epoch", [None, uuid4()], ids=["missing", "not-v7"])
async def test_a_restore_needs_a_time_ordered_epoch(window: Cluster, epoch: UUID | None) -> None:
    await expect_error(lambda: _transition(window, 0, "RESTORING", epoch), "SPA02", "epoch")


@pytest.mark.parametrize(
    ("state", "target"),
    [
        ("CLOSED", "OPEN"),
        ("CLOSED", "CLOSING"),
        ("RESTORING", "CLOSING"),
        ("OPEN", "RESTORING"),
        ("OPEN", "CLOSED"),
        ("CLOSING", "OPEN"),
        ("OPEN", "OPEN"),
        ("OPEN", "PAUSED"),
    ],
)
async def test_only_the_four_forward_edges_exist(window: Cluster, state: str, target: str) -> None:
    epoch = new_epoch()
    await _set(window, state, epoch, 7)
    await expect_error(lambda: _transition(window, 7, target, epoch), "SPA02", "not allowed")


async def test_a_stale_sequence_number_is_refused(window: Cluster) -> None:
    epoch = new_epoch()
    await _set(window, "OPEN", epoch, 7)
    await expect_error(lambda: _transition(window, 6, "CLOSING", epoch), "SPA02", "changed")


@pytest.mark.parametrize("role", RUNTIME)
async def test_runtime_roles_read_the_state_and_change_nothing(window: Cluster, role: str) -> None:
    async with connect(window, role) as connection:
        assert (await _state(connection))[0] == "CLOSED"
        await connection.rollback()
        await expect_error(
            lambda: connection.execute(text("UPDATE spa.window_state SET state = 'OPEN'")), "42501"
        )
        await connection.rollback()
        await expect_error(
            lambda: connection.execute(
                _TRANSITION, {"seq": 0, "target": "RESTORING", "epoch": new_epoch()}
            ),
            "42501",
        )


async def _admit(cluster: Cluster, role: str, startup: bool) -> str:
    async with connect(cluster, role) as connection:
        state = await connection.scalar(text("SELECT spa.window_admit(:s)"), {"s": startup})
        await connection.rollback()
    return str(state)


@pytest.mark.parametrize("role", RUNTIME)
async def test_open_admits_every_runtime_role(window: Cluster, role: str) -> None:
    await _set(window, "OPEN", new_epoch(), 2)
    assert await _admit(window, role, False) == "OPEN"


@pytest.mark.parametrize("state", ["RESTORING", "CLOSING", "CLOSED"])
@pytest.mark.parametrize("role", RUNTIME)
async def test_nothing_normal_is_admitted_unless_open(
    window: Cluster, state: str, role: str
) -> None:
    await _set(window, state, new_epoch(), 3)
    await expect_error(lambda: _admit(window, role, False), "SPA03", state)


@pytest.mark.parametrize(
    ("role", "admitted"), [("spa_dispatcher", True), ("spa_worker", True), ("spa_app", False)]
)
async def test_only_startup_jobs_are_admitted_while_restoring(
    window: Cluster, role: str, admitted: bool
) -> None:
    await _set(window, "RESTORING", new_epoch(), 1)
    if admitted:
        assert await _admit(window, role, True) == "RESTORING"
    else:
        await expect_error(lambda: _admit(window, role, True), "SPA03", "RESTORING")


@pytest.mark.parametrize("state", ["CLOSING", "CLOSED"])
async def test_startup_jobs_never_run_after_open(window: Cluster, state: str) -> None:
    await _set(window, state, new_epoch(), 3)
    await expect_error(lambda: _admit(window, "spa_dispatcher", True), "SPA03", state)


async def test_closing_waits_for_admitted_writers_and_then_admits_nobody(window: Cluster) -> None:
    epoch = new_epoch()
    await _set(window, "OPEN", epoch, 2)
    async with connect(window, "spa_worker") as worker:
        await worker.begin()
        assert await worker.scalar(text("SELECT spa.window_admit(false)")) == "OPEN"
        closing = asyncio.create_task(_transition(window, 2, "CLOSING", epoch))
        await asyncio.sleep(0.5)
        # The admitted transaction still holds the shared lock: the transition waits.
        assert not closing.done()
        await worker.commit()
    assert await asyncio.wait_for(closing, timeout=10) == 3
    await expect_error(lambda: _admit(window, "spa_worker", False), "SPA03", "CLOSING")


async def test_an_earlier_windows_epoch_is_never_reused(window: Cluster) -> None:
    earlier = new_epoch()
    await asyncio.sleep(0.002)
    current = new_epoch()
    assert current > earlier
    await _set(window, "CLOSED", current, 4)
    await expect_error(lambda: _transition(window, 4, "RESTORING", earlier), "SPA02", "epoch")
