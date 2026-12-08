"""Raw staging retention as the real worker: expiry on read, bounded deletion, disposition."""

import asyncio
import json
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.app import staging
from spa.app.ingest import Outcome
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode, WindowClosedError, WindowState
from spa.app.staging import StagingPruner, StagingUnavailableError
from spa.db import context, window
from spa.db.ingest import _DELETE_BATCH
from spa.db.window import WindowOrderError
from spa.domain.ids import new_epoch
from tests.ingest_fixtures import csv_bytes, month
from tests.integration.db.ingest_env import (
    AUGUST,
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    download,
    ingest_db,  # noqa: F401 - fixture
    ingest_env,  # noqa: F401 - fixture
)
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration


async def _stage(env: Env, rows: int = 12, tenant: Any = TENANT_A) -> Any:
    result = await env.ingestor(download(month(rows))).run(tenant, SEPTEMBER)
    assert result.outcome is Outcome.STAGED_NEW_VERSION
    [manifest] = [m for m in await env.manifests(tenant) if m.id == result.manifest_id]
    return manifest


async def _verify(env: Env, manifest_id: Any, tenant: Any = TENANT_A) -> None:
    # Through real normalization, as the worker: the only way to VERIFIED (SPA-07).
    assert (await env.normalizer().run(tenant, manifest_id)).ok


def _pruner(env: Env) -> StagingPruner:
    return StagingPruner(env.staging(), Gate(LocalOpenWindow(), RunMode.NORMAL))


async def test_verified_rows_are_deleted_and_the_manifest_kept(env: Env) -> None:
    manifest = await _stage(env)
    await _verify(env, manifest.id)
    result = await _pruner(env).run()
    assert (result.rows, result.verified, result.expired) == (12, 1, 0)
    after = await env.manifest(manifest.id)
    assert (after.status, after.raw_disposition, after.raw_deleted_rows) == (
        "RAW_DELETED",
        "VERIFIED_DELETED",
        12,
    )
    assert after.verified_at is not None and after.rows_normalized == 12  # kept
    assert await env.rows(manifest.id) == []
    [_, normalized, deleted] = await env.audits(manifest.id)
    assert (normalized.action, normalized.after_state) == ("source.normalized", "VERIFIED")
    assert (deleted.action, deleted.reason, deleted.before_state, deleted.after_state) == (
        "source.staging_deleted",
        "verified_deleted",
        "VERIFIED",
        "RAW_DELETED",
    )


async def test_expired_unverified_rows_are_deleted_as_such(env: Env) -> None:
    manifest = await _stage(env)
    await env.expire(manifest.id)
    result = await _pruner(env).run()
    assert (result.verified, result.expired, result.overdue) == (0, 1, 0)
    after = await env.manifest(manifest.id)
    assert (after.raw_disposition, after.verified_at, after.rows_normalized) == (
        "EXPIRED_UNVERIFIED",
        None,
        None,
    )
    assert [a.reason for a in await env.audits(manifest.id)] == [None, "expired_unverified"]


async def test_unverified_rows_within_their_deadline_are_kept(env: Env) -> None:
    manifest = await _stage(env)
    result = await _pruner(env).run()
    assert result.rows == 0 and len(await env.rows(manifest.id)) == 12
    assert (await env.manifest(manifest.id)).status == "STAGED"


async def test_deletion_is_bounded_resumable_and_completes_once(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(staging, "BATCH", 5)
    monkeypatch.setattr(staging, "MAX_TRANSACTIONS", 2)
    manifest = await _stage(env)
    await env.expire(manifest.id)
    first = await _pruner(env).run()
    assert (first.rows, first.expired, first.overdue) == (10, 0, 1)  # not complete yet
    assert (await env.manifest(manifest.id)).status == "STAGED"
    assert len(await env.rows(manifest.id)) == 2
    assert [a.action for a in await env.audits(manifest.id)] == ["source.version_staged"]
    second = await _pruner(env).run()
    assert (second.rows, second.expired, second.overdue) == (2, 1, 0)
    assert len(await env.audits(manifest.id)) == 2  # one disposition audit, not per batch


def _plan_nodes(plan: dict[str, Any]) -> list[dict[str, Any]]:
    return [plan, *(n for child in plan.get("Plans", []) for n in _plan_nodes(child))]


async def test_a_batch_delete_runs_once_when_statistics_miss_a_new_manifest(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The R37 condition, built deterministically: statistics taken while every raw row
    # belonged to an older manifest, then a new manifest staged. The planner now expects
    # about one row for it; the old IN (... LIMIT) form re-ran its selection per row.
    # Autovacuum is off for raw_row in this database (ingest_env), so the statistics hold.
    old = await env.ingestor(download(month(300))).run(TENANT_A, AUGUST)
    await env.sql("ANALYZE spa.raw_row")
    await _verify(env, old.manifest_id)
    assert (await _pruner(env).run()).verified == 1
    manifest = await _stage(env, rows=400)
    await _verify(env, manifest.id)
    [estimate] = await env.sql(
        "EXPLAIN (FORMAT JSON) SELECT 1 FROM spa.raw_row WHERE tenant_id = :t AND manifest_id = :m",
        t=TENANT_A,
        m=manifest.id,
    )
    assert _json(estimate[0])[0]["Plan"]["Plan Rows"] < 40  # the underestimate holds

    async with connect(env.cluster, "spa_worker", database=DATABASE) as worker:
        await worker.begin()
        await context.apply(worker, context.TenantContext(TENANT_A, context.AuthMode.SERVICE))
        explained = await worker.execute(
            text("EXPLAIN (ANALYZE, FORMAT JSON) " + _DELETE_BATCH.text),
            {"tenant_id": TENANT_A, "id": manifest.id, "batch": 100},
        )
        [plan] = _json(explained.scalar_one())
        await worker.rollback()
    nodes = _plan_nodes(plan["Plan"])
    assert {n["Actual Loops"] for n in nodes} == {1}  # nothing re-executed per row
    assert max(n["Actual Rows"] for n in nodes[1:]) == 100  # exactly the batch

    monkeypatch.setattr(staging, "BATCH", 100)
    result = await _pruner(env).run()
    assert (result.rows, result.verified, result.failed, result.overdue) == (400, 1, 0, 0)
    assert await env.rows(manifest.id) == []
    assert [a.action for a in await env.audits(manifest.id)][-1] == "source.staging_deleted"


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


async def test_an_empty_version_is_verified_and_completed(env: Env) -> None:
    result = await env.ingestor(download(csv_bytes([]))).run(TENANT_A, SEPTEMBER)
    assert (result.outcome, result.rows) == (Outcome.STAGED_NEW_VERSION, 0)
    await _verify(env, result.manifest_id)
    assert (await _pruner(env).run()).verified == 1
    after = await env.manifest(result.manifest_id)
    assert (after.raw_disposition, after.raw_deleted_rows) == ("VERIFIED_DELETED", 0)


async def test_an_audit_failure_rolls_back_the_completing_batch(env: Env) -> None:
    manifest = await _stage(env)
    await env.expire(manifest.id)
    await env.fail_audit("source.staging_deleted")
    failed = await _pruner(env).run()
    assert (failed.failed, failed.expired, failed.overdue, failed.ok) == (1, 0, 1, False)
    assert (await env.manifest(manifest.id)).status == "STAGED"
    assert len(await env.rows(manifest.id)) == 12  # the batch rolled back with it
    await env.sql("DROP TRIGGER it_fail_audit ON spa.audit_event")
    assert (await _pruner(env).run()).expired == 1


async def test_each_tenant_is_pruned_under_its_own_context(env: Env) -> None:
    a = await _stage(env, tenant=TENANT_A)
    b = await _stage(env, tenant=TENANT_B)
    await env.expire(a.id)
    result = await _pruner(env).run()
    assert result.expired == 1
    assert (await env.manifest(a.id)).status == "RAW_DELETED"
    assert (await env.manifest(b.id)).status == "STAGED"


async def test_a_deleted_version_is_never_restaged(env: Env) -> None:
    manifest = await _stage(env)
    await env.expire(manifest.id)
    await _pruner(env).run()
    again = await env.ingestor(download(month(12))).run(TENANT_A, SEPTEMBER)
    assert (again.outcome, again.manifest_id) == (Outcome.SAME_VERSION, manifest.id)
    assert await env.rows(manifest.id) == []
    assert (await env.manifest(manifest.id)).status == "RAW_DELETED"


async def test_prune_never_runs_while_the_window_is_not_open(env: Env) -> None:
    class Restoring:
        async def current(self) -> WindowState:
            return WindowState.RESTORING

    pruner = StagingPruner(env.staging(), Gate(Restoring(), RunMode.NORMAL))
    with pytest.raises(WindowClosedError):
        await pruner.run()


async def test_a_manifest_held_by_a_reader_is_skipped_and_the_rest_are_pruned(
    env: Env,
) -> None:
    held = await _stage(env, tenant=TENANT_A)
    other = await _stage(env, tenant=TENANT_B)
    await env.expire(held.id, by="0 seconds")
    await env.expire(other.id, by="0 seconds")
    async with connect(env.cluster, "admin", database=DATABASE) as reader, reader.begin():
        await reader.execute(
            text("SELECT 1 FROM spa.source_manifest WHERE id = :id FOR SHARE"),
            {"id": held.id},
        )
        result = await _pruner(env).run()  # the 2 s lock timeout on the held one only
    assert (result.failed, result.expired, result.overdue, result.ok) == (1, 1, 1, False)
    assert len(await env.rows(held.id)) == 12  # nothing deleted under the reader
    assert (await env.manifest(other.id)).status == "RAW_DELETED"
    again = await _pruner(env).run()
    assert (again.expired, again.overdue, again.ok) == (1, 0, True)


# --- The read contract (R27-M05) ---


async def _read(env: Env, manifest_id: Any, tenant: Any = TENANT_A) -> Any:
    async with env.staging().transaction() as tx:
        return await tx.staged_rows(tenant, manifest_id)


async def test_staged_rows_are_readable_before_the_deadline(env: Env) -> None:
    manifest = await _stage(env)
    rows = await _read(env, manifest.id)
    assert [r.record_number for r in rows] == list(range(1, 13))


async def test_rows_are_unreadable_from_the_deadline_even_before_prune(env: Env) -> None:
    manifest = await _stage(env)
    await env.expire(manifest.id, by="0 seconds")  # exactly at the deadline
    with pytest.raises(StagingUnavailableError):
        await _read(env, manifest.id)
    assert len(await env.rows(manifest.id)) == 12  # still there, but unreadable


async def test_a_deadline_that_passes_during_the_read_lock_wait_refuses(env: Env) -> None:
    manifest = await _stage(env)
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        # Holds the manifest and moves its deadline 400 ms ahead (exactly 168 h kept).
        await holder.execute(
            text(
                "UPDATE spa.source_manifest SET staged_at = c.t - interval '168 hours', "
                "raw_delete_by = c.t FROM (SELECT clock_timestamp() + "
                "interval '400 milliseconds' AS t) AS c WHERE id = :id"
            ),
            {"id": manifest.id},
        )
        read = asyncio.ensure_future(_read(env, manifest.id))
        await env.a_lock_waiter()  # began before the deadline; now waits for the lock
        await asyncio.sleep(0.6)  # the deadline passes; well inside the 2 s lock timeout
    with pytest.raises(StagingUnavailableError):
        await read


async def test_an_incomplete_staging_is_never_read_in_part(env: Env) -> None:
    manifest = await _stage(env)
    await env.sql(
        "DELETE FROM spa.raw_row WHERE manifest_id = :id AND record_number = 3", id=manifest.id
    )
    with pytest.raises(StagingUnavailableError):
        await _read(env, manifest.id)


async def test_verified_deleted_or_foreign_staging_is_unreadable(env: Env) -> None:
    verified = await _stage(env)
    await _verify(env, verified.id)
    with pytest.raises(StagingUnavailableError):
        await _read(env, verified.id)
    other = await _stage(env, tenant=TENANT_B)
    with pytest.raises(StagingUnavailableError):
        await _read(env, other.id)  # tenant B's manifest under tenant A


async def _restoring(env: Env, state: str, epoch: Any) -> None:
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(
            text("UPDATE spa.window_state SET state = :s, epoch = :e, seq = :q"),
            {"s": state, "e": epoch, "q": 0 if epoch is None else 1},
        )


async def _obligations(env: Env, directory: Path, epoch: Any) -> Any:
    engine = create_async_engine(env.cluster.url("spa_migrator", DATABASE), poolclass=NullPool)
    try:
        return await window.apply_obligations(engine, directory, epoch)
    finally:
        await engine.dispose()


async def test_a_restore_disposes_of_staging_that_fell_due_since_its_checkpoint(
    env: Env, tmp_path: Path
) -> None:
    # An older checkpoint holds raw rows whose deadline has passed by the time it is
    # restored: the restore deletes them before any access, exactly as the prune job would.
    manifest = await _stage(env)
    await env.expire(manifest.id)
    epoch = new_epoch()
    await _restoring(env, "RESTORING", epoch)
    try:
        result = await _obligations(env, tmp_path, epoch)
    finally:
        await _restoring(env, "CLOSED", None)
    assert (result.rows, result.expired, result.overdue, result.failed) == (12, 1, 0, 0)
    assert await env.rows(manifest.id) == []
    after = await env.manifest(manifest.id)
    assert after.raw_disposition == "EXPIRED_UNVERIFIED"


async def test_no_staging_is_disposed_of_outside_the_restore(env: Env, tmp_path: Path) -> None:
    manifest = await _stage(env)
    await env.expire(manifest.id)
    epoch = new_epoch()
    await _restoring(env, "OPEN", epoch)
    try:
        with pytest.raises(WindowOrderError, match="RESTORING"):
            await _obligations(env, tmp_path, epoch)
    finally:
        await _restoring(env, "CLOSED", None)
    assert len(await env.rows(manifest.id)) == 12
