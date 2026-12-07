"""The statistics precondition (R51-01): its relation lists, its catalog read and the refusal.

A relation analyzed while it held only dead rows keeps ``reltuples = 0`` with
``relpages > 0``. Each stage's write transaction must refuse with
``MaintenanceRequiredError`` before its first write while one of its relations is in that
state, and write exactly as before otherwise. The adverse state here is produced for real:
rows deleted, autovacuum off, then ``ANALYZE``.
"""

from collections.abc import AsyncIterator, Awaitable, Callable
from datetime import date
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from spa.app import suppliers
from spa.app.cases import BuildOutcome, CaseBuilder
from spa.app.duplicates import Detector
from spa.app.duplicates import Outcome as Detected
from spa.app.ingest import MaintenanceRequiredError
from spa.app.ingest import Outcome as Staged
from spa.app.normalize import Outcome as Normalized
from spa.app.suppliers import Outcome as Resolved
from spa.app.suppliers import Resolver
from spa.db import statistics
from spa.db.cases import PostgresCaseStore
from spa.db.duplicates import PostgresDuplicateStore
from spa.db.statistics import STAGES, StatisticsUnverifiedError, require_statistics
from spa.db.suppliers import PostgresSupplierStore
from spa.domain import case_plan as cp
from spa.domain import duplicates as dup
from spa.domain.supplier_names import fingerprint as name_fingerprint
from tests.ingest_fixtures import csv_bytes
from tests.integration.db.case_env import GATE, builder, line, loaded, published
from tests.integration.db.ingest_env import (
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, require_database
from tests.integration.db.test_cases_build import expire_all

require_database()
pytestmark = pytest.mark.integration

OCTOBER = date(2026, 10, 1)
ACME = [line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
        line(2, "Acme Widgets Ltd", "1250.00", "03/09/2026")]  # fmt: skip
LATER = [line(1, "Beta Supplies Ltd", "300.00", "02/10/2026"),
         line(2, "Beta Supplies Ltd", "300.00", "03/10/2026")]  # fmt: skip

# What each stage inserts (an update that keeps its keys probes no foreign key), and the
# relations each guard it fires reads: explicit pairs, checked against the functions.
WRITES = {
    "normalize": ("payment", "payment_rejection", "normalized_version", "audit_event"),
    "resolve": ("supplier_key", "supplier", "supplier_alias", "supplier_resolution",
                "audit_event"),
    "detect": ("duplicate_run", "duplicate_run_slot", "duplicate_reversal", "duplicate_flag",
               "duplicate_run_seal", "audit_event"),
    "cases": ("case_build", "case_build_target", "case_build_batch_plan", "review_case",
              "case_revision", "case_revision_seal", "case_flag", "case_payment",
              "case_build_case", "case_link", "case_build_supersede", "case_build_batch",
              "case_build_seal", "audit_event"),
}  # fmt: skip
GUARD_READS = {
    "normalize": {
        "guard_source_manifest": ("payment", "payment_rejection", "raw_row"),
        "guard_outcome": ("source_manifest",),
        "require_verified": ("source_manifest",),
    },
    "resolve": {
        "guard_supplier_alias": ("payment",),
        "require_key_alias": ("supplier", "supplier_alias"),
        "guard_supplier": ("supplier_key",),
        "guard_supplier_resolution": ("payment", "source_manifest", "supplier_alias",
                                      "supplier_key"),
    },
    "detect": {
        "guard_duplicate_unsealed": ("duplicate_run_seal",),
        "guard_duplicate_slot": ("duplicate_run",),
        "guard_duplicate_flag": ("duplicate_run", "duplicate_run_slot", "payment", "supplier",
                                 "supplier_alias", "supplier_key"),
        "guard_duplicate_reversal": ("duplicate_run", "duplicate_run_slot", "payment",
                                     "supplier", "supplier_alias", "supplier_key"),
        "guard_duplicate_seal": ("duplicate_flag", "duplicate_reversal", "duplicate_run",
                                 "duplicate_run_slot", "supplier_resolution"),
        "require_duplicate_seal": ("duplicate_run_seal",),
    },
    "cases": {
        "guard_case_build": ("case_build", "case_build_seal"),
        "guard_case_build_open": ("case_build", "case_build_seal"),
        "guard_case_batch_open": ("case_build_batch",),
        "guard_case_revision_unsealed": ("case_revision_seal",),
        "require_case_revision_seal": ("case_revision_seal",),
        "guard_case_revision_seal": ("case_flag", "case_payment", "case_revision",
                                     "review_case"),
        "guard_case_flag": ("case_build_target", "case_revision", "duplicate_flag"),
        "guard_case_payment": ("case_build_target", "case_revision", "duplicate_reversal",
                               "duplicate_run", "payment"),
        "guard_case_build_case": ("case_revision",),
        "guard_case_link": ("review_case",),
        "guard_review_case": ("case_build", "case_build_seal", "case_revision",
                              "case_revision_seal", "review_case", "review_decision"),
        "guard_case_build_batch": ("case_build", "case_build_batch_plan", "case_build_case",
                                   "case_build_seal", "case_build_supersede", "case_link"),
        "guard_case_build_seal": ("case_build", "case_build_batch", "case_build_batch_plan",
                                  "case_build_case", "case_build_seal",
                                  "case_build_supersede", "case_build_target", "case_link",
                                  "case_payment", "case_revision", "duplicate_run",
                                  "duplicate_run_seal", "duplicate_run_slot", "review_case",
                                  "supplier_resolution"),
    },
}  # fmt: skip
VIEWS = {"detect": ("month_supplier_coverage",),
         "cases": ("month_supplier_coverage", "duplicate_current_run")}  # fmt: skip
EXEMPT = {"tenant", "audit_event", "normalized_version"}

# A view's base tables, through nested views.
_BASE = text(
    "WITH RECURSIVE dep(oid) AS (SELECT CAST(:view AS regclass)::oid "
    "UNION SELECT d.refobjid FROM dep JOIN pg_rewrite r ON r.ev_class = dep.oid "
    "JOIN pg_depend d ON d.objid = r.oid AND d.classid = 'pg_rewrite'::regclass "
    "AND d.refclassid = 'pg_class'::regclass AND d.refobjid <> dep.oid) "
    "SELECT c.relname FROM dep JOIN pg_class c ON c.oid = dep.oid WHERE c.relkind = 'r'"
)


async def _admin_sql(env: Env, statement: str, **params: Any) -> list[Any]:
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        admin = await admin.execution_options(isolation_level="AUTOCOMMIT")
        result = await admin.execute(text(statement), params)
        return list(result) if result.returns_rows else []


@pytest.fixture
async def autovacuum_off(env: Env) -> AsyncIterator[None]:
    # Autovacuum stays off for the test, so only the test's ANALYZE sets statistics.
    tables = sorted({t for names in STAGES.values() for t in names})
    for table in tables:
        await _admin_sql(env, f"ALTER TABLE spa.{table} SET (autovacuum_enabled = off)")
    try:
        yield
    finally:
        for table in tables:
            await _admin_sql(env, f"ALTER TABLE spa.{table} RESET (autovacuum_enabled)")


async def adverse(env: Env, table: str) -> None:
    """Leave ``table`` holding only dead rows, then analyze it: the known adverse state."""
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(text(f"DELETE FROM spa.{table}"))
    await _admin_sql(env, f"ANALYZE spa.{table}")
    [state] = await _admin_sql(
        env, "SELECT reltuples, relpages FROM pg_class WHERE oid = CAST(:r AS regclass)",
        r=f"spa.{table}",
    )  # fmt: skip
    assert state.reltuples == 0 and state.relpages > 0, state  # not vacuous


async def _check(env: Env, stage: statistics.Stage) -> None:
    async with env.worker_transaction() as connection:
        await require_statistics(connection, stage)


async def _count(env: Env, table: str) -> int:
    return int((await env.sql(f"SELECT count(*) AS n FROM spa.{table}"))[0].n)


async def _staged(env: Env, lines: list[list[str]], period: date) -> UUID:
    result = await env.ingestor(download(csv_bytes(lines))).run(TENANT_A, period)
    assert result.outcome is Staged.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    return result.manifest_id


# --- The lists against the catalog ---------------------------------------------------------


async def test_every_listed_relation_is_a_table_the_owner_holds(env: Env) -> None:
    listed = sorted({t for names in STAGES.values() for t in names})
    rows = await env.sql(
        "SELECT c.relname, CAST(c.relkind AS text) AS relkind, "
        "pg_get_userbyid(c.relowner) AS owner FROM pg_class c "
        "WHERE c.relnamespace = 'spa'::regnamespace AND c.relname = ANY(:names)",
        names=listed,
    )
    assert sorted((r.relname, r.relkind, r.owner) for r in rows) == [
        (t, "r", "spa_migrator") for t in listed
    ]


@pytest.mark.parametrize("stage", list(STAGES))
async def test_each_stage_lists_what_its_writes_probe(env: Env, stage: statistics.Stage) -> None:
    listed = set(STAGES[stage]) | EXEMPT
    targets = await env.sql(
        "SELECT DISTINCT t.relname AS target FROM pg_constraint k "
        "JOIN pg_class s ON s.oid = k.conrelid JOIN pg_class t ON t.oid = k.confrelid "
        "WHERE k.contype = 'f' AND s.relnamespace = 'spa'::regnamespace "
        "AND s.relname = ANY(:written)",
        written=list(WRITES[stage]),
    )
    assert {r.target for r in targets} <= listed
    for function, reads in GUARD_READS[stage].items():
        [source] = await env.sql(
            "SELECT prosrc FROM pg_proc WHERE proname = :f AND pronamespace = 'spa'::regnamespace",
            f=function,
        )
        for relation in reads:
            assert f"spa.{relation}" in source.prosrc, (function, relation)
            assert relation in listed, (function, relation)
    for view in VIEWS.get(stage, ()):
        bases = {r.relname for r in await env.sql(_BASE.text, view=f"spa.{view}")}
        assert bases and bases <= listed, (view, bases - listed)


# --- The catalog read ----------------------------------------------------------------------


async def test_a_clean_database_is_ready_for_every_stage(env: Env) -> None:
    for stage in STAGES:
        await _check(env, stage)


async def test_the_adverse_state_refuses_naming_the_relation(
    env: Env, autovacuum_off: None
) -> None:
    await loaded(env, ACME)
    await adverse(env, "payment")
    for stage in STAGES:
        with pytest.raises(MaintenanceRequiredError) as refused:
            await _check(env, stage)
        assert (refused.value.stage, refused.value.relations) == (stage, ("payment",))


async def test_a_missing_or_wrong_relation_is_never_ready(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    lists = dict(STAGES)
    monkeypatch.setattr(statistics, "STAGES", lists)
    lists["normalize"] = ("payment", "no_such_table")
    with pytest.raises(DBAPIError, match="no_such_table"):
        await _check(env, "normalize")
    lists["normalize"] = ("payment", "payment_supplier")  # a view, not a table
    with pytest.raises(StatisticsUnverifiedError):
        await _check(env, "normalize")
    lists["normalize"] = ("payment", "payment")
    with pytest.raises(StatisticsUnverifiedError):
        await _check(env, "normalize")


async def test_a_failed_catalog_read_is_never_ready(env: Env) -> None:
    async with env.worker_transaction() as connection:
        with pytest.raises(DBAPIError):
            await connection.execute(text("SELECT 1 / 0"))
        with pytest.raises(DBAPIError):  # the aborted transaction: an error, never "ready"
            await require_statistics(connection, "normalize")


# --- Each stage refuses at its write, writing nothing ---------------------------------------


async def test_normalization_refuses_before_its_first_write(env: Env, autovacuum_off: None) -> None:
    await loaded(env, ACME)
    await adverse(env, "payment")
    manifest = await _staged(env, LATER, OCTOBER)
    audits = await _count(env, "audit_event")
    result = await env.normalizer().run(TENANT_A, manifest)
    assert result.outcome is Normalized.MAINTENANCE_REQUIRED, result
    assert await _count(env, "payment") == 0
    assert await _count(env, "normalized_version") == 1  # September's only
    assert await _count(env, "audit_event") == audits


async def test_resolution_refuses_before_its_first_chunk(env: Env, autovacuum_off: None) -> None:
    await loaded(env, ACME)
    await adverse(env, "supplier_alias")
    manifest = await _staged(env, LATER, OCTOBER)
    assert (await env.normalizer().run(TENANT_A, manifest)).ok
    audits = await _count(env, "audit_event")
    result = await _resolver(env).run(TENANT_A, manifest)
    assert (result.outcome, result.chunks) == (Resolved.MAINTENANCE_REQUIRED, 0), result
    assert await _count(env, "supplier_alias") == 0
    assert await _count(env, "supplier_resolution") == 1  # September's only
    assert await _count(env, "audit_event") == audits


async def test_detection_refuses_before_its_publication(env: Env, autovacuum_off: None) -> None:
    await published(env, ACME)
    await adverse(env, "duplicate_flag")
    manifest = await loaded(env, LATER, OCTOBER)
    runs, audits = await _count(env, "duplicate_run"), await _count(env, "audit_event")
    result = await _detector(env).run(TENANT_A, manifest)
    assert result.outcome is Detected.MAINTENANCE_REQUIRED, result
    assert result.run_id is None
    assert (await _count(env, "duplicate_run"), await _count(env, "audit_event")) == (
        runs, audits,
    )  # fmt: skip


async def test_the_case_build_refuses_before_it_starts(env: Env, autovacuum_off: None) -> None:
    await published(env, ACME)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    await adverse(env, "case_flag")
    await published(env, LATER, OCTOBER)  # the targets changed: a new build is due
    builds, audits = await _count(env, "case_build"), await _count(env, "audit_event")
    result = await builder(env).run(TENANT_A)
    assert result.outcome is BuildOutcome.MAINTENANCE_REQUIRED, result
    assert result.build_id is None
    assert (await _count(env, "case_build"), await _count(env, "audit_event")) == (
        builds, audits,
    )  # fmt: skip


def _resolver(env: Env) -> Resolver:
    return Resolver(PostgresSupplierStore(env.worker), GATE, name_fingerprint())


def _detector(env: Env) -> Detector:
    return Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint())


# --- A refusal between committed units, and the recovery -----------------------------------

TWO_PAIRS = [*ACME, line(3, "Beta Gadgets Ltd", "900.00", "03/09/2026"),
             line(4, "Beta Gadgets Ltd", "900.00", "06/09/2026")]  # fmt: skip
_DEAD_SEAL = (
    "INSERT INTO spa.case_build_seal (tenant_id, build_id, aggregate, components, "
    "incomplete_components, gap_targets) VALUES (:t, gen_random_uuid(), 0, 0, 0, 0)"
)
_DEAD_RESOLUTION = (
    "INSERT INTO spa.supplier_resolution SELECT :t, gen_random_uuid(), 'name-norm/1', "
    "CAST(:fp AS text), now(), "
    "0, 0, 0, 0, 0, 0, 0, 0"
)


async def dead_row(env: Env, table: str, insert: str) -> None:
    """Give an empty ``table`` one aborted row and analyze it: the known adverse state."""
    params = {"t": TENANT_A, "fp": name_fingerprint()}
    async with (
        connect(env.cluster, "admin", database=DATABASE) as admin,
        admin.begin() as transaction,
    ):
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(text(insert), params)
        await transaction.rollback()
    await _admin_sql(env, f"ANALYZE spa.{table}")
    [state] = await _admin_sql(
        env, "SELECT reltuples, relpages FROM pg_class WHERE oid = CAST(:r AS regclass)",
        r=f"spa.{table}",
    )  # fmt: skip
    assert state.reltuples == 0 and state.relpages > 0, state  # not vacuous


async def owner_maintains(env: Env, *tables: str) -> None:
    async with connect(env.cluster, "spa_migrator", database=DATABASE) as owner:
        owner = await owner.execution_options(isolation_level="AUTOCOMMIT")
        for table in tables:
            await owner.exec_driver_sql(f"VACUUM (ANALYZE, INDEX_CLEANUP ON) spa.{table}")


class StopAfterFirst(PostgresCaseStore):
    """Real batches; after the first commits, ``step`` runs once."""

    def __init__(self, env: Env, step: Callable[[], Awaitable[None]]) -> None:
        super().__init__(env.worker)
        self.step = step

    async def publish(self, tenant_id: UUID, build_id: UUID, batch: cp.PlannedBatch) -> None:
        await super().publish(tenant_id, build_id, batch)
        if batch.batch_no == 1:
            await self.step()


async def test_a_build_refused_between_batches_keeps_them_and_completes_later(
    env: Env, autovacuum_off: None
) -> None:
    await published(env, TWO_PAIRS)
    store = StopAfterFirst(env, lambda: dead_row(env, "case_build_seal", _DEAD_SEAL))
    stopped = await CaseBuilder(store, GATE, cp.CaseCaps(batch_cases=1)).run(TENANT_A)
    assert (stopped.outcome, stopped.reason, stopped.generation) == (
        BuildOutcome.MAINTENANCE_REQUIRED, "case_build_seal", 1,
    ), stopped  # fmt: skip
    assert stopped.build_id is not None and stopped.counts
    assert await store.receipted_batches(TENANT_A, stopped.build_id) == {1}
    assert await _count(env, "review_case") == 1  # the first batch's case, kept
    assert await _count(env, "case_build_seal") == 0  # nothing became current

    await owner_maintains(env, "case_build_seal")
    # The open build holds the tenant until its deadline: maintenance alone doesn't end it.
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.BUILD_IN_PROGRESS
    await expire_all(env)
    done = await builder(env).run(TENANT_A)
    assert (done.outcome, done.generation) == (BuildOutcome.SEALED, 2), done
    assert await _count(env, "review_case") == 2  # one per pair, none duplicated


class FailAfterFirstChunk(PostgresSupplierStore):
    """Real chunks; after the first commits, ``step`` runs once."""

    def __init__(self, env: Env, step: Callable[[], Awaitable[None]]) -> None:
        super().__init__(env.worker)
        self.step: Callable[[], Awaitable[None]] | None = step

    async def write(self, *args: Any, **kwargs: Any) -> Any:
        written = await super().write(*args, **kwargs)
        if self.step is not None:
            step, self.step = self.step, None
            await step()
        return written


async def test_a_resolution_refused_between_chunks_keeps_them_and_completes_on_rerun(
    env: Env, autovacuum_off: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(suppliers, "CHUNK", 1)  # one spelling per committed chunk
    manifest = await _staged(env, TWO_PAIRS, SEPTEMBER)
    assert (await env.normalizer().run(TENANT_A, manifest)).ok
    store = FailAfterFirstChunk(env, lambda: dead_row(env, "supplier_resolution", _DEAD_RESOLUTION))
    resolver = Resolver(store, GATE, name_fingerprint())
    stopped = await resolver.run(TENANT_A, manifest)
    assert (stopped.outcome, stopped.chunks) == (Resolved.MAINTENANCE_REQUIRED, 1), stopped
    assert await _count(env, "supplier_alias") == 1  # the first chunk, kept
    assert manifest in await _resolver(env).backlog(TENANT_A)  # still unresolved

    await owner_maintains(env, "supplier_resolution")
    done = await _resolver(env).run(TENANT_A, manifest)
    assert done.outcome is Resolved.RESOLVED, done
    assert done.counts is not None and done.counts.distinct_spellings == 2
    assert await _count(env, "supplier_alias") == 2
