"""The attended nonterminal-age check against a provisioned database, as spa_migrator.

Bound to the window's epoch, read only, every tenant under the ordinary row policy.
"""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
from scripts.window.outbox_age import UnboundError, check
from sqlalchemy import event, text

from spa.domain.ids import new_epoch
from tests.integration.db.seed import OUTBOX_A
from tests.integration.db.support import Cluster, connect, require_database

require_database()
pytestmark = pytest.mark.integration


async def _admin(cluster: Cluster, statement: str, **params: object) -> None:
    async with connect(cluster, "admin") as admin:
        await admin.execute(text(statement), params)
        await admin.commit()


@pytest.fixture
async def window_open(cluster: Cluster) -> AsyncIterator[UUID]:
    """The window OPEN in a fresh epoch; the state row and the seeded rows restored after."""
    async with connect(cluster, "admin") as admin:
        before = (await admin.execute(text("SELECT state, epoch, seq FROM spa.window_state"))).one()
        created = (
            await admin.execute(
                text("SELECT created_at FROM spa.outbox WHERE id = :i"), {"i": OUTBOX_A}
            )
        ).scalar_one()
    epoch = new_epoch()
    await _admin(cluster, "UPDATE spa.window_state SET state = 'OPEN', epoch = :e", e=epoch)
    yield epoch
    await _admin(
        cluster,
        "UPDATE spa.window_state SET state = :s, epoch = :e, seq = :q",
        s=before.state,
        e=before.epoch,
        q=before.seq,
    )
    await _admin(
        cluster, "UPDATE spa.outbox SET created_at = :c WHERE id = :i", c=created, i=OUTBOX_A
    )


async def test_every_tenants_live_rows_are_counted_by_the_migrator(
    cluster: Cluster, window_open: UUID
) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        age = await check(connection, window_open)
    assert (age.epoch, age.tenants, age.live, age.overdue) == (window_open, 3, 2, 0)
    assert age.oldest_seconds is not None and age.oldest_seconds >= 0
    # The database's own clock, before the first tenant's read and at the last.
    assert age.started_at <= age.checked_at


async def test_a_row_live_for_more_than_45_minutes_is_overdue(
    cluster: Cluster, window_open: UUID
) -> None:
    await _admin(
        cluster,
        "UPDATE spa.outbox SET created_at = clock_timestamp() - interval '46 minutes' "
        "WHERE id = :i",
        i=OUTBOX_A,
    )
    async with connect(cluster, "spa_migrator") as connection:
        age = await check(connection, window_open)
    assert age.overdue == 1 and age.oldest_seconds is not None and age.oldest_seconds >= 2760


async def test_another_epoch_or_a_window_not_open_is_refused(
    cluster: Cluster, window_open: UUID
) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        with pytest.raises(UnboundError):
            await check(connection, new_epoch())
    await _admin(cluster, "UPDATE spa.window_state SET state = 'CLOSING'")
    async with connect(cluster, "spa_migrator") as connection:
        with pytest.raises(UnboundError):
            await check(connection, window_open)


async def test_the_check_is_read_only_and_sends_only_its_fixed_statements(
    cluster: Cluster, window_open: UUID
) -> None:
    sent: list[str] = []

    def record(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        sent.append(" ".join(statement.split()))

    async with connect(cluster, "spa_migrator") as connection:
        event.listen(connection.sync_connection, "before_cursor_execute", record)
        await check(connection, window_open)
    # The migrator owns the schema, so the transaction itself must refuse writes.
    assert sent[0] == "SET TRANSACTION READ ONLY"
    assert all(s.startswith(("SET TRANSACTION", "SELECT")) for s in sent), sent
    assert not any(word in s.upper() for s in sent for word in ("INSERT", "UPDATE ", "DELETE"))
