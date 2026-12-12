"""The case-row guards cost key probes per inserted row, whatever plan the joins would get.

A hosted build timed out inside ``guard_case_payment`` on a few dozen lines: the guard's
set-based join let the planner read the tenant's payments wholesale. Each guard now probes
by key per inserted row, so its reads follow the rows written, not the planner's choice.
"""

from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.cases import BuildOutcome, CaseBuilder
from spa.db import cases as store
from spa.db.cases import PostgresCaseStore
from spa.db.source_scope import use_tenant
from spa.domain import case_plan as cp
from tests.integration.db.case_env import GATE, line, published
from tests.integration.db.ingest_env import (
    TENANT_A,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import require_database

require_database()
pytestmark = pytest.mark.integration

# Three duplicate pairs among many unrelated payments of the same tenant.
LINES = [
    *(line(n, f"Pair {n} Ltd", f"{1000 + n}.00", "02/09/2026") for n in range(1, 4)),
    *(line(n + 3, f"Pair {n} Ltd", f"{1000 + n}.00", "05/09/2026") for n in range(1, 4)),
    *(line(n, f"Filler {n} Ltd", f"{n}.{n % 100:02d}", "10/09/2026") for n in range(7, 400)),
]
# Rows a relation gave this transaction: sequential reads, plus index fetches, which are
# counted on each index rather than the table.
_ROWS = (
    "(pg_stat_get_xact_tuples_returned(CAST('spa.{t}' AS regclass)) + coalesce((SELECT "
    "sum(pg_stat_get_xact_tuples_fetched(i.indexrelid)) FROM pg_index i "
    "WHERE i.indrelid = CAST('spa.{t}' AS regclass)), 0))"
)
_READS = text(f"SELECT {_ROWS.format(t='payment')}, {_ROWS.format(t='duplicate_flag')}")


class _JoinPlannedStore(PostgresCaseStore):
    """The real batch write with nested loops off, recording the rows its writes read."""

    def __init__(self, engine: Any) -> None:
        super().__init__(engine)
        self.reads: list[tuple[int, int, int]] = []

    async def publish(self, tenant_id: UUID, build_id: UUID, batch: cp.PlannedBatch) -> None:
        async def work(connection: AsyncConnection) -> None:
            await use_tenant(connection, tenant_id)
            await self._fence(connection, tenant_id, build_id)
            await store._check_pins(connection, tenant_id, batch)
            # The adverse plan shape: every join hashed or merged over whole relations.
            await connection.execute(text("SET LOCAL enable_nestloop = off"))
            before = (await connection.execute(_READS)).one()
            items = [i for i in batch.items if isinstance(i, cp.Projection)]
            await store._write_components(connection, tenant_id, build_id, batch.batch_no, items)
            after = (await connection.execute(_READS)).one()
            lines = sum(len(p.content.lines) for p in items if p.content is not None)
            self.reads.append((after[0] - before[0], after[1] - before[1], lines))
            await connection.execute(
                store._RECEIPT,
                {"t": tenant_id, "b": build_id, "n": batch.batch_no, "d": batch.items_digest},
            )

        await store._atomic(self._engine, work)


async def test_the_case_guards_read_only_the_rows_they_check(env: Env) -> None:
    await published(env, LINES)
    built = _JoinPlannedStore(env.worker)
    result = await CaseBuilder(built, GATE).run(TENANT_A)
    assert result.outcome is BuildOutcome.SEALED, result
    [(payments_read, flags_read, lines)] = built.reads
    assert lines == 6
    # A few key probes per line (foreign keys and guards), never the tenant's 399 payments:
    # the join this replaced read 387 of them here.
    assert payments_read <= 10 * lines, payments_read
    assert flags_read <= 10 * 3, flags_read
