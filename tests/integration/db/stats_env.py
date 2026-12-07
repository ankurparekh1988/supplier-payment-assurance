"""Helpers for the statistics precondition's tests: the known adverse state, made real."""

from collections.abc import AsyncIterator
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL

from spa.app.ingest import Outcome as Staged
from spa.db.maintain import Target
from spa.db.statistics import STAGES
from tests.ingest_fixtures import csv_bytes
from tests.integration.db.case_env import line
from tests.integration.db.ingest_env import DATABASE, TENANT_A, Env, download
from tests.integration.db.support import connect

OCTOBER = date(2026, 10, 1)
ACME = [line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
        line(2, "Acme Widgets Ltd", "1250.00", "03/09/2026")]  # fmt: skip
LATER = [line(1, "Beta Supplies Ltd", "300.00", "02/10/2026"),
         line(2, "Beta Supplies Ltd", "300.00", "03/10/2026")]  # fmt: skip


async def admin_sql(env: Env, statement: str, **params: Any) -> list[Any]:
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        admin = await admin.execution_options(isolation_level="AUTOCOMMIT")
        result = await admin.execute(text(statement), params)
        return list(result) if result.returns_rows else []


@pytest.fixture(name="autovacuum_off")
async def autovacuum_off_fixture(env: Env) -> AsyncIterator[None]:
    # Autovacuum stays off for the test, so only the test's ANALYZE sets statistics.
    tables = sorted({t for names in STAGES.values() for t in names})
    for table in tables:
        await admin_sql(env, f"ALTER TABLE spa.{table} SET (autovacuum_enabled = off)")
    try:
        yield
    finally:
        for table in tables:
            await admin_sql(env, f"ALTER TABLE spa.{table} RESET (autovacuum_enabled)")


async def adverse(env: Env, *tables: str) -> None:
    """Leave each table holding only dead rows, then analyze it: the known adverse state.

    Each table must hold rows first, so the state is real (asserted), never vacuous.
    """
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        for table in tables:
            await admin.execute(text(f"DELETE FROM spa.{table}"))
    for table in tables:
        await admin_sql(env, f"ANALYZE spa.{table}")
    states = await admin_sql(
        env, "SELECT relname, reltuples, relpages FROM pg_class "
        "WHERE relnamespace = 'spa'::regnamespace AND relname = ANY(:names)",
        names=list(tables),
    )  # fmt: skip
    assert len(states) == len(tables)
    assert all(s.reltuples == 0 and s.relpages > 0 for s in states), states  # not vacuous


async def assert_truncated(env: Env, *tables: str) -> None:
    """The vacuumed state: each table analyzed while empty, with no pages left."""
    states = await admin_sql(
        env, "SELECT relname, relpages FROM pg_class "
        "WHERE relnamespace = 'spa'::regnamespace AND relname = ANY(:names)",
        names=list(tables),
    )  # fmt: skip
    assert len(states) == len(tables) and all(s.relpages == 0 for s in states), states


async def staged(env: Env, lines: list[list[str]], period: date) -> UUID:
    result = await env.ingestor(download(csv_bytes(lines))).run(TENANT_A, period)
    assert result.outcome is Staged.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    return result.manifest_id


def owner_target(env: Env, **changes: Any) -> tuple[Target, URL]:
    """The disposable database as the maintenance target, and the owner's connection."""
    url = env.cluster.url("spa_migrator", DATABASE)
    return Target(url.host or "", url.port or 5432, DATABASE), url.set(**changes)
