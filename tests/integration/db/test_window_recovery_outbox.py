"""A window recreated from its checkpoint: pending work and a poison obligation survive.

The outbox half of WIN-1, through the real steps: dump at close, the database dropped,
an empty one restored by the non-superuser administrator and verified, then the start
(begin-restore, obligations, reconcile, startup logins, OPEN) and the real dispatcher and
consumer. The pending task completes exactly once; the unpublished poison obligation
comes back unpublished and is published once.
"""

from collections.abc import AsyncIterator
from datetime import timedelta
from pathlib import Path

import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.app.lifecycle import WindowState
from spa.db import window
from spa.db.auth import DatabaseTarget
from spa.db.checkpoint import PgTools, dump, restore, verify
from spa.db.roles import RUNTIME_LOGINS
from spa.domain.envelope import seal
from spa.domain.ids import new_epoch
from tests.integration.db.checkpoint_env import (
    KEYS,
    QUOTED,
    checkpoint_admin,  # noqa: F401 - fixture
    pg_tools,  # noqa: F401 - fixture
    superuser,
    target,
    window_closed,
)
from tests.integration.db.outbox_env import (
    _TEST_SCHEMA,
    DATABASE,
    SERVICE,
    Env,
    outbox_db,  # noqa: F401 - fixture
    outbox_env,  # noqa: F401 - fixture
)
from tests.integration.db.support import Cluster, connect, recreate_database, require_database
from tests.integration.queue_support import require_queue

require_database()
require_queue()
pytestmark = pytest.mark.integration


@pytest.fixture
async def recreated(env: Env) -> AsyncIterator[Env]:
    """Afterwards: the database back with the superuser and the window as tests expect."""
    yield env
    await superuser(env.cluster, f"ALTER DATABASE {DATABASE} OWNER TO CURRENT_USER")
    await superuser(
        env.cluster,
        "UPDATE spa.window_state SET state = 'CLOSED', epoch = NULL, seq = 0",
        database=DATABASE,
    )
    await superuser(
        env.cluster,
        "ALTER ROLE spa_checkpoint NOLOGIN",
        *(f"ALTER ROLE {role} LOGIN" for role in RUNTIME_LOGINS),
    )


async def _poison(env: Env) -> object:
    task = await env.insert(actor=SERVICE)
    await env.sql(
        "UPDATE spa.outbox SET status = 'DEAD', failure_count = 5, "
        "terminal_at = clock_timestamp() WHERE id = :id",
        id=task.outbox_id,
    )
    await env.sql(
        "INSERT INTO spa.poison_obligation (outbox_id, replay_count, tenant_id) "
        "VALUES (:id, 0, :t)",
        id=task.outbox_id,
        t=task.tenant_id,
    )
    return task


async def _start(cluster: Cluster, epoch: object, tmp_path: Path) -> None:
    async with connect(cluster, "spa_migrator", database=DATABASE) as migrator:
        await window.begin_restore(migrator, epoch)  # type: ignore[arg-type]
    engine = create_async_engine(cluster.url("spa_migrator", DATABASE), poolclass=NullPool)
    try:
        obligations = tmp_path / "obligations"
        obligations.mkdir()
        await window.apply_obligations(engine, obligations, epoch)  # type: ignore[arg-type]
    finally:
        await engine.dispose()
    async with connect(cluster, "spa_migrator", database=DATABASE) as migrator:
        await window.reconcile(migrator, epoch)  # type: ignore[arg-type]
    async with connect(cluster, "admin") as admin_connection:
        await window.set_logins(admin_connection, ("spa_worker", "spa_dispatcher"), enabled=True)
    async with connect(cluster, "spa_migrator", database=DATABASE) as migrator:
        opened = await window.advance(migrator, WindowState.OPEN, epoch)  # type: ignore[arg-type]
    assert opened.state is WindowState.OPEN
    async with connect(cluster, "admin") as admin_connection:
        await window.set_logins(admin_connection, ("spa_app",), enabled=True)


async def test_pending_work_and_a_poison_obligation_survive_a_recreated_window(
    recreated: Env, admin: DatabaseTarget, tools: PgTools, tmp_path: Path
) -> None:
    env = recreated
    pending = await env.age(await env.insert(), 12)  # due for the sweep, never published
    poisoned = await _poison(env)

    async with window_closed(env.cluster, DATABASE) as epoch:
        archive = tmp_path / "close.dump"
        checkpoint = target(env.cluster, "spa_checkpoint", DATABASE)
        manifest = await dump(checkpoint, archive, epoch, new_epoch(), KEYS, tools)
        assert manifest.invariants["outbox.PENDING"] == 1
        assert manifest.invariants["outbox.DEAD"] == 1

        # Teardown: the window's database is gone; an empty one takes its place.
        await recreate_database(DATABASE)
        await superuser(env.cluster, f"ALTER DATABASE {DATABASE} OWNER TO {QUOTED}")
        await restore(admin, DATABASE, archive, manifest, KEYS, tools)
        await verify(checkpoint, DATABASE, manifest)
        await superuser(env.cluster, "ALTER ROLE spa_checkpoint NOLOGIN")
    # The test handler's own tables are test-only, so never in a product checkpoint.
    await superuser(env.cluster, *_TEST_SCHEMA, database=DATABASE)
    await superuser(env.cluster, *(f"ALTER ROLE {r} NOLOGIN" for r in RUNTIME_LOGINS))

    await _start(env.cluster, new_epoch(), tmp_path)

    restored_obligation = await env.sql(
        "SELECT replay_count, published_at FROM spa.poison_obligation WHERE outbox_id = :id",
        id=poisoned.outbox_id,  # type: ignore[attr-defined]
    )
    assert restored_obligation == [(0, None)]
    run = await env.dispatcher().run()
    assert (run.published, run.poisoned) == (1, 1)
    [message] = await env.received()
    consumer = env.consumer()
    assert await consumer.handle(message) == "done"
    # A second delivery of the same task changes nothing.
    await env.work.send(seal(pending, env.key), timedelta(minutes=5))
    [again] = await env.received()
    assert await consumer.handle(again) == "duplicate"
    assert await env.effects(pending) == 1
    assert (await env.row(pending)).status == "DONE"
    assert (await env.row(poisoned)).status == "POISONED"  # type: ignore[arg-type]
    [(published,)] = await env.sql(
        "SELECT published_at IS NOT NULL FROM spa.poison_obligation WHERE outbox_id = :id",
        id=poisoned.outbox_id,  # type: ignore[attr-defined]
    )
    assert published is True
    assert len(await env.received(env.poison)) == 1
