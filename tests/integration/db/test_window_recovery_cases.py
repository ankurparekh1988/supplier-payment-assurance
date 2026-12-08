"""A window recreated from its checkpoint: an accepted human decision comes back exactly.

The decision half of WIN-1. A case is built by the real use cases from six published
months and decided as the API role; the checkpoint is restored into an empty database by
the non-superuser administrator and verified, and every decision row, with the case it
closed, matches the original column for column.
"""

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import pytest

from spa.db.auth import DatabaseTarget
from spa.db.checkpoint import PgTools, dump, restore, verify
from spa.domain.ids import new_epoch
from tests.integration.db.case_env import builder, cases, covered_world, decide, line
from tests.integration.db.checkpoint_env import (
    KEYS,
    QUOTED,
    RESTORED,
    checkpoint_admin,  # noqa: F401 - fixture
    pg_tools,  # noqa: F401 - fixture
    superuser,
    target,
    window_closed,
)
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    Env,
    ingest_db,  # noqa: F401 - fixture
    ingest_env,  # noqa: F401 - fixture
)
from tests.integration.db.support import (
    Cluster,
    connect,
    recreate_database,
    require_database,
    rows,
)

require_database()
pytestmark = pytest.mark.integration

THREE_COPIES = [
    line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
    line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),
    line(3, "Acme Widgets Ltd", "1250.00", "08/09/2026"),
]
# Every column, as text, so a restore that changed any value or type shows.
_DECISIONS = "SELECT d::text FROM spa.review_decision d ORDER BY d.id"
_CASES = "SELECT c::text FROM spa.review_case c ORDER BY c.id"


@pytest.fixture
async def closing(env: Env) -> AsyncIterator[Env]:
    yield env
    await superuser(
        env.cluster,
        "UPDATE spa.window_state SET state = 'CLOSED', epoch = NULL, seq = 0",
        database=DATABASE,
    )


async def _snapshot(cluster: Cluster, database: str) -> tuple[list[Any], list[Any]]:
    async with connect(cluster, "admin", database=database) as connection:
        return await rows(connection, _DECISIONS), await rows(connection, _CASES)


async def test_an_accepted_decision_is_restored_exactly(
    closing: Env, admin: DatabaseTarget, tools: PgTools, tmp_path: Path
) -> None:
    env = closing
    await covered_world(env, THREE_COPIES)
    await builder(env).run(TENANT_A)
    [case] = await cases(env)
    await decide(env, case.id, "DUPLICATE_RECOVERY_REQUESTED")
    [decided] = await cases(env)
    assert decided.status == "CONFIRMED_BY_HUMAN"
    decisions, closed_cases = await _snapshot(env.cluster, DATABASE)
    assert len(decisions) == 1

    async with window_closed(env.cluster, DATABASE) as epoch:
        archive = tmp_path / "close.dump"
        checkpoint = target(env.cluster, "spa_checkpoint", DATABASE)
        manifest = await dump(checkpoint, archive, epoch, new_epoch(), KEYS, tools)
        await recreate_database(RESTORED)
        await superuser(env.cluster, f"ALTER DATABASE {RESTORED} OWNER TO {QUOTED}")
        await restore(admin, RESTORED, archive, manifest, KEYS, tools)
        await verify(checkpoint, RESTORED, manifest)

    assert await _snapshot(env.cluster, RESTORED) == (decisions, closed_cases)
