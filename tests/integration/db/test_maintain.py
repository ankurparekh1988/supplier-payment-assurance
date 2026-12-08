"""The owner's maintenance command: its target and safety checks, its verification, and
recovery from the known adverse state, including a snapshot that keeps dead rows."""

from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.engine import URL

from spa.app.ingest import MaintenanceRequiredError
from spa.app.normalize import Outcome as Normalized
from spa.db import maintain as command
from spa.db import statistics
from spa.db.ingest import PostgresIngestStore
from spa.db.maintain import (
    MaintenanceFailedError,
    MaintenanceRefusedError,
    Target,
    maintain,
    parse_target,
)
from spa.db.statistics import STAGES, Stage, require_statistics
from tests.integration.db.case_env import loaded
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.stats_env import (
    ACME,
    LATER,
    OCTOBER,
    admin_sql,
    adverse,
    owner_target,
    staged,
)
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration


async def _vacuums(env: Env, table: str = "payment") -> int:
    [row] = await admin_sql(
        env, "SELECT pg_stat_get_vacuum_count(CAST(:r AS regclass)) AS n", r=f"spa.{table}"
    )
    return int(row.n)


async def _ready(env: Env, stage: Stage) -> None:
    async with env.worker_transaction() as connection:
        await require_statistics(connection, stage)


@pytest.mark.parametrize("stage", list(STAGES))
async def test_maintenance_clears_the_adverse_state_and_shows_its_work(
    env: Env, stage: Stage
) -> None:
    await loaded(env, ACME)
    await adverse(env, "payment")  # in every stage's list
    with pytest.raises(MaintenanceRequiredError):
        await _ready(env, stage)
    target, url = owner_target(env)
    done = await maintain(stage, target, url)
    assert [m.relation for m in done] == list(STAGES[stage])
    [payment] = [m for m in done if m.relation == "payment"]
    assert payment.pages[0] > 0 and payment.rows == (0, 0) and payment.pages[1] == 0
    await _ready(env, stage)


def test_only_a_loopback_target_is_accepted() -> None:
    assert parse_target("127.0.0.1:5432/spa") == Target("127.0.0.1", 5432, "spa")
    assert parse_target("[::1]:5433/spa") == Target("::1", 5433, "spa")
    for value in ("db.example.com:5432/spa", "10.0.0.5:5432/spa", "127.0.0.1/spa",
                  "127.0.0.1:5432", "127.0.0.1:port/spa"):  # fmt: skip
        with pytest.raises(MaintenanceRefusedError):
            parse_target(value)


@pytest.fixture
async def worker_connected(env: Env) -> AsyncIterator[None]:
    async with connect(env.cluster, "spa_worker", database=DATABASE) as worker:
        await worker.execute(text("SELECT 1"))
        yield


async def test_a_wrong_target_identity_or_schema_is_refused_before_any_vacuum(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, url = owner_target(env)
    before = await _vacuums(env)
    refusals: list[tuple[Target, URL]] = [
        # The same database name on another instance: refused before connecting.
        (target, url.set(port=(url.port or 5432) + 1)),
        (Target(target.host, target.port, "postgres"), url),  # the target isn't configured
        (Target(target.host, target.port, "postgres"), url.set(database="postgres")),
        (target, env.cluster.url("spa_worker", DATABASE)),  # the worker, not the owner
    ]
    for wrong_target, wrong_url in refusals:
        with pytest.raises(MaintenanceRefusedError):
            await maintain("normalize", wrong_target, wrong_url)
    monkeypatch.setattr(command, "code_head", lambda: "0000_not_this_schema")
    with pytest.raises(MaintenanceRefusedError, match="migration head"):
        await maintain("normalize", target, url)
    assert await _vacuums(env) == before


async def test_a_relation_the_owner_doesnt_hold_is_refused(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A scratch table the administrator owns, listed for the stage: real grants untouched.
    target, url = owner_target(env)
    before = await _vacuums(env)
    await admin_sql(env, "CREATE TABLE spa.it_not_owned (x integer)")
    monkeypatch.setitem(statistics.STAGES, "normalize", ("payment", "it_not_owned"))
    try:
        with pytest.raises(MaintenanceRefusedError, match="tables the owner holds"):
            await maintain("normalize", target, url)
    finally:
        await admin_sql(env, "DROP TABLE spa.it_not_owned")
    assert await _vacuums(env) == before


async def test_a_connected_application_session_is_refused(env: Env, worker_connected: None) -> None:
    target, url = owner_target(env)
    before = await _vacuums(env)
    with pytest.raises(MaintenanceRefusedError, match="spa_worker=1"):
        await maintain("normalize", target, url)
    assert await _vacuums(env) == before


@pytest.mark.parametrize(
    ("statement", "reason"),
    [
        ("DO $$ BEGIN RAISE WARNING 'skipped'; END $$ -- {}", "warning"),
        ("ANALYZE spa.{}", "counters"),  # analyzed, never vacuumed
    ],
)
async def test_an_unverified_or_warning_step_fails_and_stops(
    env: Env, monkeypatch: pytest.MonkeyPatch, statement: str, reason: str
) -> None:
    target, url = owner_target(env)
    first, second = STAGES["normalize"][:2]
    before = await _vacuums(env, second)
    monkeypatch.setattr(command, "VACUUM", statement)
    with pytest.raises(MaintenanceFailedError, match=f"{first}: .*{reason}"):
        await maintain("normalize", target, url)
    assert await _vacuums(env, second) == before  # nothing after the failure


# The final readback asks for every relation at once (each single-relation read is left
# intact): one variant loses the rows, one returns a relation twice.
_ALL = "cardinality(CAST(:oids AS oid[])) > 1"


@pytest.mark.parametrize(
    "statement",
    [
        f"{command._STATE.text} AND NOT {_ALL}",
        f"{command._STATE.text} UNION ALL ({command._STATE.text} AND {_ALL} LIMIT 1)",
    ],
    ids=["missing", "duplicated"],
)
async def test_a_final_readback_without_exactly_the_relations_fails(
    env: Env, monkeypatch: pytest.MonkeyPatch, statement: str
) -> None:
    target, url = owner_target(env)
    monkeypatch.setattr(command, "_STATE", text(statement))
    with pytest.raises(MaintenanceFailedError, match="readback"):
        await maintain("normalize", target, url)


async def test_a_lock_or_the_deadline_stops_maintenance(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    target, url = owner_target(env)
    _, second, third = STAGES["normalize"][:3]
    before = await _vacuums(env, third)
    monkeypatch.setattr(command, "LOCK_TIMEOUT_MS", 200)
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        await holder.execute(text(f"LOCK TABLE spa.{second} IN ACCESS EXCLUSIVE MODE"))
        with pytest.raises(MaintenanceFailedError, match=f"{second}: SQLSTATE 55P03"):
            await maintain("normalize", target, url)
        monkeypatch.setattr(command, "LOCK_TIMEOUT_MS", 60_000)
        monkeypatch.setattr(command, "DEADLINE_SECONDS", 1.0)
        with pytest.raises(MaintenanceFailedError, match=r"deadline|SQLSTATE 57014"):
            await maintain("normalize", target, url)
    assert await _vacuums(env, third) == before


async def test_a_held_snapshot_fails_the_postcondition_until_released(
    env: Env,
) -> None:
    # A session outside the application roles (it passes the quiescence check) takes its
    # snapshot while the payments are still live; they are then deleted and analyzed.
    await loaded(env, ACME)
    target, url = owner_target(env)
    manifest = await staged(env, LATER, OCTOBER)
    async with connect(env.cluster, "admin", database=DATABASE) as reader:
        transaction = await reader.begin()
        await reader.execute(text("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ"))
        assert (await reader.execute(text("SELECT count(*) FROM spa.payment"))).scalar() == 2
        await adverse(env, "payment")
        with pytest.raises(MaintenanceFailedError, match=r"payment \(dead rows"):
            await maintain("normalize", target, url)
        before = await _written(env, manifest)
        refused = await env.normalizer().run(TENANT_A, manifest)  # the real job, still held
        assert refused.outcome is Normalized.MAINTENANCE_REQUIRED, refused
        assert await _written(env, manifest) == before
        await transaction.rollback()  # the snapshot is released
    await maintain("normalize", target, url)
    result = await env.normalizer().run(TENANT_A, manifest)  # the same version
    assert (result.outcome, result.rows_normalized) == (Normalized.NORMALIZED, 2), result


async def _written(env: Env, manifest: UUID) -> tuple[Any, ...]:
    """The version's state, its payments and rejections, and every audit event."""
    [row] = await admin_sql(
        env,
        "SELECT m.status, (SELECT count(*) FROM spa.payment WHERE manifest_id = m.id) AS paid, "
        "(SELECT count(*) FROM spa.payment_rejection WHERE manifest_id = m.id) AS rejected, "
        "(SELECT count(*) FROM spa.audit_event) AS audits "
        "FROM spa.source_manifest m WHERE m.id = :m",
        m=manifest,
    )
    return tuple(row)


async def test_an_analyze_overlapping_an_uncommitted_insert_is_refused_until_maintained(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The real staging transaction inserts its rows; before it commits, another session
    # analyzes raw_row. ANALYZE doesn't count another transaction's uncommitted rows as live,
    # so the table is recorded with pages and no rows, then the rows commit. No row is ever
    # deleted (the table starts truncated), so this isn't the dead-row cause.
    insert = PostgresIngestStore._insert
    during: list[tuple[Any, ...]] = []

    async def overlapped(self: PostgresIngestStore, connection: Any, *args: Any) -> None:
        await insert(self, connection, *args)
        await admin_sql(env, "ANALYZE spa.raw_row")
        during.append(await _raw_rows(env))

    assert await _raw_rows(env) == (-1, 0, 0)  # never analyzed, no pages, no rows
    monkeypatch.setattr(PostgresIngestStore, "_insert", overlapped)
    manifest = await staged(env, LATER, OCTOBER)
    monkeypatch.undo()
    assert during == [(0, 1, 0)]  # analyzed as empty; the rows not yet committed
    assert await _raw_rows(env) == (0, 1, 2)  # the same state, with both rows committed
    before = await _written(env, manifest)
    refused = await env.normalizer().run(TENANT_A, manifest)
    assert refused.outcome is Normalized.MAINTENANCE_REQUIRED, refused
    assert await _written(env, manifest) == before
    target, url = owner_target(env)
    await maintain("normalize", target, url)
    assert (await _raw_rows(env))[0] == 2
    result = await env.normalizer().run(TENANT_A, manifest)  # the same version
    assert (result.outcome, result.rows_normalized) == (Normalized.NORMALIZED, 2), result


async def _raw_rows(env: Env) -> tuple[float, int, int]:
    """raw_row's ``reltuples`` and ``relpages``, and its committed rows."""
    [row] = await admin_sql(
        env,
        "SELECT c.reltuples, c.relpages, (SELECT count(*) FROM spa.raw_row) AS committed "
        "FROM pg_class c WHERE c.oid = CAST('spa.raw_row' AS regclass)",
    )
    return (row.reltuples, row.relpages, row.committed)


async def test_hosted_maintenance_refuses_a_database_in_another_window(env: Env) -> None:
    # The hosted path's own check, run through the shared core on the local server; the
    # Azure endpoint, Entra login and TLS are proven on the real server.
    from spa.db.maintain import HostedTarget, _run
    from spa.domain.ids import new_epoch

    target, url = owner_target(env)
    current, other = new_epoch(), new_epoch()
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        await admin.execute(
            text("UPDATE spa.window_state SET state = 'OPEN', epoch = :e, seq = 2"), {"e": current}
        )
        await admin.commit()
    try:
        hosted = HostedTarget("local", target.host, target.port, target.database, other)
        with pytest.raises(MaintenanceRefusedError, match="another window"):
            await _run("normalize", hosted, url, {})
        done = await _run(
            "normalize",
            HostedTarget("local", target.host, target.port, target.database, current),
            url,
            {},
        )
        assert [m.relation for m in done] == list(STAGES["normalize"])
    finally:
        async with connect(env.cluster, "admin", database=DATABASE) as admin:
            await admin.execute(
                text("UPDATE spa.window_state SET state = 'CLOSED', epoch = NULL, seq = 0")
            )
            await admin.commit()
