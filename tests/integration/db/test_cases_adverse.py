"""Case-build writes on adverse statistics (R51-01; SPA-10).

The case tables' statistics are taken while they are empty and kept, with autovacuum off.
Detection's own relations get the owner's maintenance first in every case, so only the
build's write path is under test.

Vacuumed: a build must seal exactly under the ordinary limits (2 s statement and lock, 10 s
transaction), and the native foreign keys it adds (``case_flag`` to the class-carrying flag
key, ``case_payment`` to the payment) must each probe one row through their index.

Dead rows: one real build, then the case tables are left holding only dead rows and
analyzed (the known adverse state). Unmaintained, the next build refuses before its first
write (MAINTENANCE_REQUIRED) and writes nothing; after the owner's ``maintain`` of the
stage, the same build seals exactly within the limits.
"""

import json
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from typing import Any

import pytest
from sqlalchemy import event
from sqlalchemy.engine import ExceptionContext
from sqlalchemy.exc import DBAPIError

from spa.app.cases import BuildOutcome
from spa.db.maintain import maintain
from spa.db.source_scope import use_tenant
from tests.integration.db.case_env import builder, detected, line, loaded
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.stats_env import adverse, assert_truncated, owner_target
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration

CASE_TABLES = (
    "case_build", "case_build_target", "case_build_batch_plan", "review_case", "case_revision",
    "case_revision_seal", "case_flag", "case_payment", "case_build_case", "case_link",
    "case_build_supersede", "case_build_batch", "case_build_seal", "review_decision",
)  # fmt: skip
BUILT = (  # the relations one build writes (no decisions, links or supersessions here)
    "case_build", "case_build_target", "case_build_batch_plan", "review_case", "case_revision",
    "case_revision_seal", "case_flag", "case_payment", "case_build_case", "case_build_batch",
    "case_build_seal",
)  # fmt: skip
PAIRS = 1_500  # one case each: three COMPONENT batches at 500 cases


@asynccontextmanager
async def adverse_statistics(env: Env, vacuumed: bool) -> AsyncIterator[None]:
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        admin = await admin.execution_options(isolation_level="AUTOCOMMIT")
        for table in CASE_TABLES:
            await admin.exec_driver_sql(f"ALTER TABLE spa.{table} SET (autovacuum_enabled = off)")
            await admin.exec_driver_sql(f"{'VACUUM ' if vacuumed else ''}ANALYZE spa.{table}")
        if vacuumed:
            await assert_truncated(env, *CASE_TABLES)
        try:
            yield
        finally:
            for table in CASE_TABLES:
                await admin.exec_driver_sql(f"ALTER TABLE spa.{table} RESET (autovacuum_enabled)")


async def _written(env: Env) -> list[int]:
    return [
        (await env.sql(f"SELECT count(*) AS n FROM spa.{t} WHERE tenant_id = :t", t=TENANT_A))[0].n
        for t in ("review_case", "case_revision", "case_flag", "case_payment", "case_build_seal")
    ]


def _nodes(plan: dict[str, Any]) -> Iterator[dict[str, Any]]:
    yield plan
    for child in plan.get("Plans", []):
        yield from _nodes(child)


async def _probe(env: Env, statement: str, types: str, args: str) -> list[dict[str, Any]]:
    plans = []
    for mode in ("force_custom_plan", "force_generic_plan"):
        async with (
            connect(env.cluster, "admin", database=DATABASE) as connection,
            connection.begin(),
        ):
            await use_tenant(connection, TENANT_A)
            await connection.exec_driver_sql(f"SET LOCAL plan_cache_mode = {mode}")
            await connection.exec_driver_sql(f"PREPARE probe {types} AS {statement}")
            [[explained]] = await connection.exec_driver_sql(
                f"EXPLAIN (ANALYZE, FORMAT JSON) EXECUTE probe({args})"
            )
            await connection.rollback()
        document = explained if isinstance(explained, list) else json.loads(explained)
        plans.append(document[0]["Plan"])
    return plans


@pytest.mark.parametrize(
    ("vacuumed", "maintained"),
    [(True, False), (False, False), (False, True)],
    ids=["vacuumed_empty", "dead_rows_empty", "dead_rows_maintained"],
)
async def test_case_writes_stay_bounded_on_stale_statistics(
    env: Env, vacuumed: bool, maintained: bool, record_property: Callable[[str, object], None]
) -> None:
    unmaintained = not vacuumed and not maintained
    async with adverse_statistics(env, vacuumed):
        lines = []
        for i in range(PAIRS):
            name = f"Pair Supplier {i:05d} Ltd"
            lines += [line(2 * i + 1, name, "900.00", "02/09/2026"),
                      line(2 * i + 2, name, "900.00", "03/09/2026")]  # fmt: skip
        manifest = await loaded(env, lines)
        await maintain("detect", *owner_target(env))  # detection's own step, every case
        await detected(env, manifest)
        if not vacuumed:
            # One real build, then its relations left holding only dead rows.
            assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
            await adverse(env, *BUILT)
        [stats] = await env.sql(
            "SELECT reltuples FROM pg_class WHERE oid = 'spa.case_flag'::regclass"
        )
        assert stats.reltuples <= 0  # still believed empty: the adverse case
        if maintained:
            await maintain("cases", *owner_target(env))
        errors: list[tuple[str | None, str]] = []

        def seen(context: ExceptionContext) -> None:
            state = getattr(context.original_exception, "sqlstate", None)
            errors.append((state, " ".join((context.statement or "").split()[:3])))

        event.listen(env.worker.sync_engine, "handle_error", seen)
        result = None
        try:
            result = await builder(env).run(TENANT_A)
        except DBAPIError:
            pass  # the job reports it as a failure; checked below
        finally:
            event.remove(env.worker.sync_engine, "handle_error", seen)
    assert errors == [], errors
    if unmaintained:
        # Refused before the build's first write: nothing written, no database error.
        assert result is not None and result.outcome is BuildOutcome.MAINTENANCE_REQUIRED
        assert result.build_id is None, result
        assert await _written(env) == [0, 0, 0, 0, 0]
        record_property("unmaintained_outcome", result.outcome.value)
        return
    assert result is not None and result.outcome is BuildOutcome.SEALED, result
    assert await _written(env) == [PAIRS, PAIRS, PAIRS, 2 * PAIRS, 1]
    # The native foreign keys the build adds: one full-key probe through their index.
    [flag] = await env.sql("SELECT run_id, pair_key, later_payment_id FROM spa.case_flag LIMIT 1")
    probes = [
        (
            "SELECT 1 FROM ONLY spa.duplicate_flag x WHERE tenant_id OPERATOR(pg_catalog.=) $1 "
            "AND run_id OPERATOR(pg_catalog.=) $2 AND pair_key OPERATOR(pg_catalog.=) $3 "
            "AND restricted_class OPERATOR(pg_catalog.=) 'STANDARD' FOR KEY SHARE OF x",
            "(uuid, uuid, text)",
            f"'{TENANT_A}', '{flag.run_id}', '{flag.pair_key}'",
        ),
        (
            "SELECT 1 FROM ONLY spa.payment x WHERE tenant_id OPERATOR(pg_catalog.=) $1 "
            "AND id OPERATOR(pg_catalog.=) $2 FOR KEY SHARE OF x",
            "(uuid, uuid)",
            f"'{TENANT_A}', '{flag.later_payment_id}'",
        ),
    ]
    for statement, types, args in probes:
        for plan in await _probe(env, statement, types, args):
            [scan] = [n for n in _nodes(plan) if n.get("Relation Name")]
            assert scan["Node Type"] in ("Index Scan", "Index Only Scan"), scan
            assert (scan["Actual Loops"], scan["Actual Rows"]) == (1, 1), scan
