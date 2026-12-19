"""The queue worker on PostgreSQL 16 and the Azurite queue, as the real ``spa_worker``.

Interleavings are driven by real transactions and database time (leases are expired by
moving ``lease_until``), never by sleeping for the real lease length.
"""

import asyncio
import base64
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from spa.app.dispatch import FastPath
from spa.app.lifecycle import Gate, RunMode, UnconfiguredWindow, WindowState
from spa.app.tasks import Consumer, Grant, Lease, LeaseLostError, Task
from spa.db import context
from spa.db.outbox import PostgresWorkerStore, PostgresWorkerTransaction, bounded
from spa.domain.envelope import Envelope, seal
from tests.integration.db.outbox_env import (
    ANALYST,
    CLERK,
    DATABASE,
    EVENT,
    FAST,
    SERVICE,
    TENANT_A,
    TENANT_B,
    Env,
    Script,
    handler,
    open_gate,
    outbox_db,  # noqa: F401 - fixture
    outbox_env,  # noqa: F401 - fixture
)
from tests.integration.db.support import connect, require_database
from tests.integration.queue_support import require_queue
from tests.tokens import DIRECTORY, OTHER_DIRECTORY

require_database()
require_queue()
pytestmark = pytest.mark.integration


# A failed task's message becomes visible again at once, so each retry is one receive.
RETRY_NOW = replace(FAST, failure_backoff=timedelta(0))


async def _one(env: Env) -> list[str]:
    consumer = env.consumer()
    return [await consumer.handle(m) for m in await env.received()]


# --- Publication to effect ---


async def test_fast_path_plus_sweep_duplicate_gives_one_effect(env: Env) -> None:
    # Created 12 minutes ago (creation time is signed, so it is set before sending).
    task = await env.age(await env.insert(), 12)
    assert await FastPath(env.work, env.key).publish(task) == "sent"
    report = await env.dispatcher().run()
    assert report.published == 1
    outcomes = sorted(await _one(env))
    assert outcomes == ["done", "duplicate"]
    assert await env.effects(task) == 1 and await env.processed(task) == 1
    row = await env.row(task)
    assert row.status == "DONE" and row.terminal_at is not None and row.lease_owner is None
    assert await env.received() == []  # both deleted


async def test_a_rolled_back_insert_publishes_nothing(env: Env) -> None:
    with pytest.raises(RuntimeError):
        async with env.app.begin() as connection:
            await context.apply(
                connection, context.TenantContext(TENANT_A, context.AuthMode.SERVICE)
            )
            await connection.execute(
                text(
                    "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, "
                    "actor_service) VALUES (gen_random_uuid(), :t, :e, 'it:rolled', 'SERVICE', :s)"
                ),
                {"t": TENANT_A, "e": EVENT, "s": SERVICE},
            )
            raise RuntimeError("business step failed")
    assert await env.sql("SELECT 1 FROM spa.outbox WHERE dedup_key = 'it:rolled'") == []
    report = await env.dispatcher().run()
    assert report.published == 0
    assert await env.received() == []


async def test_a_killed_worker_mid_handler_gives_a_single_effect(env: Env) -> None:
    task = await env.insert()
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    # The first worker took the lease, then died before finishing.
    async with env.store().transaction() as tx:
        loaded = await tx.load(task.tenant_id, task.outbox_id)
        assert loaded is not None
        dead_gen = await tx.acquire(loaded.task, "dead-worker", timedelta(minutes=5))
    assert dead_gen is not None
    # While the dead lease is live, a redelivery is deferred, never deleted.
    assert await env.consumer().handle(message) == "deferred"
    await env.expire_lease(task)
    await env.work.send(message.body, timedelta(minutes=5))
    assert await _one(env) == ["done"]
    assert await env.effects(task) == 1
    # The dead worker can't finish, renew or fail over the new owner.
    stale = Grant("dead-worker", dead_gen)
    async with env.store().transaction() as tx:
        await tx.use_service_context(TENANT_A)
        assert not await tx.fence(loaded.task, stale)
        assert not await tx.renew(loaded.task, stale, timedelta(minutes=5))
        assert await tx.record_failure(loaded.task, stale) is None
    assert (await env.row(task)).failure_count == 0


async def test_a_stale_owner_cannot_renew_send_or_commit_after_takeover(env: Env) -> None:
    task = await env.insert()
    async with env.store().transaction() as tx:
        loaded = await tx.load(task.tenant_id, task.outbox_id)
        assert loaded is not None
        first = await tx.acquire(loaded.task, "a", timedelta(minutes=5))
    assert first is not None
    lease_a = Lease(env.store(), loaded.task, Grant("a", first), timedelta(minutes=5))
    async with lease_a.external_send() as gen:
        assert gen == first  # a live lease may send, carrying its generation
    await env.expire_lease(task)
    async with env.store().transaction() as tx:
        await tx.use_service_context(TENANT_A)
        second = await tx.acquire(loaded.task, "b", timedelta(minutes=5))
    assert second == first + 1
    with pytest.raises(LeaseLostError):
        async with lease_a.external_send():
            pytest.fail("a stale owner reached the external call")
    async with env.store().transaction() as tx:
        await tx.use_service_context(TENANT_A)
        assert not await tx.fence(loaded.task, Grant("a", first))
        assert await tx.fence(loaded.task, Grant("b", second))


async def test_only_one_external_attempt_is_in_flight_per_lease(env: Env) -> None:
    task = await env.insert()
    async with env.store().transaction() as tx:
        loaded = await tx.load(task.tenant_id, task.outbox_id)
        assert loaded is not None
        gen = await tx.acquire(loaded.task, "a", timedelta(minutes=5))
    assert gen is not None
    lease = Lease(env.store(), loaded.task, Grant("a", gen), timedelta(minutes=5))
    async with lease.external_send():
        with pytest.raises(RuntimeError):
            async with lease.external_send():
                pytest.fail("a second attempt started")


async def test_a_slow_handler_keeps_its_lease_and_the_sweep_leaves_it(env: Env) -> None:
    task = await env.insert()
    task = await env.age(task, 12)

    async def slow(_: Task, __: Lease) -> None:
        # Longer than several heartbeats; the sweep runs meanwhile.
        await asyncio.sleep(0.7)
        report = await env.dispatcher().run()
        assert report.published == 0

    consumer = env.consumer({EVENT: handler(Script(during_prepare=slow))})
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await consumer.handle(message) == "done"
    row = await env.row(task)
    assert (row.status, row.failure_count, row.publish_count) == ("DONE", 0, 0)
    assert await env.effects(task) == 1


async def test_a_lost_receipt_still_completes_once(env: Env) -> None:
    task = await env.insert()
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    # Someone else's visibility update replaces the receipt this delivery holds.
    await env.work.hide(message, timedelta(seconds=1))
    assert await env.consumer().handle(message) == "done"
    assert await env.effects(task) == 1
    await asyncio.sleep(1.5)
    assert await _one(env) == ["duplicate"]
    assert await env.effects(task) == 1


# --- Envelopes ---


def _forge(envelope_wire: str, **changes: object) -> str:
    fields = json.loads(base64.b64decode(envelope_wire))
    fields.update(changes)
    return base64.b64encode(json.dumps(fields).encode()).decode()


async def test_bad_signature_and_tampering_change_nothing(env: Env) -> None:
    task = await env.insert()
    wire = seal(task, env.key)
    for body in (
        seal(task, b"x" * 32),
        _forge(wire, dedup_key="it:other"),
        _forge(wire, tenant_id=str(TENANT_B)),
        _forge(wire, replay_count=1),
        "not base64!",
    ):
        await env.work.send(body, timedelta(minutes=5))
    before = await env.row(task)
    assert await _one(env) == ["rejected"] * 5
    assert await env.row(task) == before
    assert await env.audits(task) == []
    assert await env.received() == []


async def test_a_signed_envelope_for_another_tenant_finds_nothing(env: Env) -> None:
    task = await env.insert(TENANT_A)
    await env.work.send(seal(replace(task, tenant_id=TENANT_B), env.key), timedelta(minutes=5))
    assert await _one(env) == ["missing"]
    assert (await env.row(task)).status == "PENDING"
    assert await env.audits(task) == []


async def test_a_signed_mismatch_is_audited_from_the_authoritative_row(env: Env) -> None:
    task = await env.insert()
    await env.work.send(seal(replace(task, dedup_key="it:forged"), env.key), timedelta(minutes=5))
    await env.work.send(seal(replace(task, replay_count=3), env.key), timedelta(minutes=5))
    assert await _one(env) == ["mismatch", "mismatch"]
    row = await env.row(task)
    assert (row.status, row.lease_owner, row.failure_count) == ("PENDING", None, 0)
    audits = await env.audits(task)
    assert [(a.tenant_id, a.actor_kind, a.action, a.outcome, a.reason) for a in audits] == [
        (TENANT_A, "SYSTEM", "outbox.envelope_rejected", "REFUSED", "envelope_mismatch")
    ] * 2


async def test_a_pruned_or_unknown_row_is_rejected_not_executed(env: Env) -> None:
    task = await env.insert()
    await env.sql("DELETE FROM spa.outbox WHERE id = :id", id=task.outbox_id)
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    assert await _one(env) == ["missing"]
    assert await env.effects(task) == 0


# --- Authorization of the task's actor ---


async def test_a_revoked_actor_ends_in_a_safe_terminal_outcome(env: Env) -> None:
    clerk = await _new_member(env, "ap_clerk")
    task = await env.insert(actor=(clerk, DIRECTORY))
    await env.sql("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s", s=clerk)
    await FastPath(env.work, env.key).publish(task)
    assert await _one(env) == ["refused"]
    row = await env.row(task)
    assert (row.status, row.outcome) == ("DONE", "actor_revoked")
    assert await env.effects(task) == 0 and await env.processed(task) == 1
    assert await env.sql(
        "SELECT outcome FROM it_effects.refusal WHERE outbox_id = :id", id=task.outbox_id
    ) == [("actor_revoked",)]
    assert [a.reason for a in await env.audits(task)] == ["actor_revoked"]
    assert await env.received() == []
    # Never republished.
    task = await env.age(task, 60)
    assert (await env.dispatcher().run()).published == 0


async def test_revocation_during_preparation_prevents_the_effect(env: Env) -> None:
    clerk = await _new_member(env, "ap_clerk")
    task = await env.insert(actor=(clerk, DIRECTORY))

    async def revoke(_: Task, __: Lease) -> None:
        await env.sql(
            "UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s", s=clerk
        )

    consumer = env.consumer({EVENT: handler(Script(during_prepare=revoke))})
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await consumer.handle(message) == "refused"
    assert await env.effects(task) == 0
    assert (await env.row(task)).outcome == "actor_revoked"


async def test_the_same_oid_in_another_directory_is_not_the_actor(env: Env) -> None:
    task = await env.insert(actor=(CLERK, OTHER_DIRECTORY))
    await FastPath(env.work, env.key).publish(task)
    assert await _one(env) == ["refused"]
    assert (await env.row(task)).outcome == "actor_revoked"
    assert await env.effects(task) == 0


async def test_an_actor_without_the_permission_is_unauthorized(env: Env) -> None:
    task = await env.insert(actor=(ANALYST, DIRECTORY))
    await FastPath(env.work, env.key).publish(task)
    assert await _one(env) == ["refused"]
    assert (await env.row(task)).outcome == "unauthorized"


async def test_services_run_only_their_own_task_types(env: Env) -> None:
    allowed = await env.insert(actor=SERVICE)
    other = await env.insert(actor="other_service")
    for task in (allowed, other):
        await FastPath(env.work, env.key).publish(task)
    assert sorted(await _one(env)) == ["done", "refused"]
    assert await env.effects(allowed) == 1 and await env.effects(other) == 0
    assert (await env.row(other)).outcome == "unauthorized"


async def test_an_unknown_handler_never_runs_or_reports_success(env: Env) -> None:
    task = await env.insert(event="it_unregistered")
    consumer = env.consumer(timings=RETRY_NOW)
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    for expected in ["failed"] * 4 + ["dead"]:
        [message] = await env.received()
        assert await consumer.handle(message) == expected
    row = await env.row(task)
    assert (row.status, row.failure_count, row.outcome) == ("DEAD", 5, None)
    assert await env.processed(task) == 0


async def test_the_worker_locks_membership_and_never_updates_it(env: Env) -> None:
    async with env.worker.begin() as connection:
        with pytest.raises(Exception, match="permission denied"):
            await connection.execute(text("UPDATE spa.membership SET revoked_at = now()"))


# --- Failures, DEAD and poison ---


async def test_five_recorded_failures_make_dead_with_one_obligation(env: Env) -> None:
    task = await env.insert()
    consumer = env.consumer({EVENT: handler(Script(prepare_fails=True))}, timings=RETRY_NOW)
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    outcomes = []
    for _ in range(5):
        [message] = await env.received()
        outcomes.append(await consumer.handle(message))
    assert outcomes == ["failed"] * 4 + ["dead"]
    row = await env.row(task)
    assert (row.status, row.lease_owner, row.terminal_at is not None) == ("DEAD", None, True)
    assert await env.sql(
        "SELECT replay_count, published_at FROM spa.poison_obligation WHERE outbox_id = :id",
        id=task.outbox_id,
    ) == [(0, None)]
    # A sixth delivery never starts: the row is terminal.
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    assert await _one(env) == ["duplicate"]


async def test_delivery_counts_alone_never_make_dead(
    env: Env, caplog: pytest.LogCaptureFixture
) -> None:
    task = await env.insert()
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await env.consumer().handle(replace(message, dequeue_count=25)) == "done"
    assert "kind=deliveries_without_failure" in caplog.text
    assert (await env.row(task)).status == "DONE"


async def test_dead_and_success_race_in_both_orders(env: Env) -> None:
    # Success holds the fence lock; an admin fail waits, then finds it processed.
    task = await env.insert()
    async with env.store().transaction() as tx:
        loaded = await tx.load(task.tenant_id, task.outbox_id)
        assert loaded is not None
        gen = await tx.acquire(loaded.task, "w", timedelta(minutes=5))
    assert gen is not None
    grant = Grant("w", gen)
    async with env.store().transaction() as tx:
        await tx.use_service_context(TENANT_A)
        assert await tx.fence(loaded.task, grant)
        stale_failure = asyncio.create_task(_fail_in_new_transaction(env, loaded.task, grant))
        await asyncio.sleep(0.3)
        assert not stale_failure.done()  # waiting on the fence lock
        await tx.finish(loaded.task, None)
    assert await stale_failure is None
    assert (await env.row(task)).status == "DONE"

    # The other order: DEAD first, then the late success can't fence.
    task = await env.insert()
    await env.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=task.outbox_id)
    async with env.store().transaction() as tx:
        loaded = await tx.load(task.tenant_id, task.outbox_id)
        assert loaded is not None
        gen = await tx.acquire(loaded.task, "w", timedelta(minutes=5))
    assert gen is not None
    assert await _fail_in_new_transaction(env, loaded.task, Grant("w", gen)) == 5
    async with env.store().transaction() as tx:
        await tx.use_service_context(TENANT_A)
        assert not await tx.fence(loaded.task, Grant("w", gen))
        assert await tx.acquire(loaded.task, "x", timedelta(minutes=5)) is None
    assert (await env.row(task)).status == "DEAD"


async def _fail_in_new_transaction(env: Env, task: Task, grant: Grant) -> int | None:
    async with env.store().transaction() as tx:
        return await tx.record_failure(task, grant)


async def test_a_stale_wake_up_after_replay_mutates_nothing(env: Env) -> None:
    task = await env.insert()
    await env.sql(
        "UPDATE spa.outbox SET replay_count = 1, replayed_by = :o, replayed_by_tid = :t "
        "WHERE id = :id",
        o=CLERK,
        t=DIRECTORY,
        id=task.outbox_id,
    )
    before = await env.row(task)
    await env.work.send(seal(task, env.key), timedelta(minutes=5))  # generation 0
    assert await _one(env) == ["stale"]
    assert await env.row(task) == before
    assert await env.audits(task) == []


async def test_a_closed_window_starts_nothing(env: Env) -> None:
    task = await env.insert()
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    closed = Gate(UnconfiguredWindow(), RunMode.NORMAL)
    assert await env.consumer(gate=closed).handle(message) == "closed"
    row = await env.row(task)
    assert (row.status, row.lease_gen) == ("PENDING", 0)


async def test_the_worker_cannot_see_another_tenants_row(env: Env) -> None:
    task = await env.insert(TENANT_B, actor=SERVICE)
    async with env.store().transaction() as tx:
        assert await tx.load(TENANT_A, task.outbox_id) is None
        assert await tx.load(TENANT_B, task.outbox_id) is not None


async def _new_member(env: Env, role: str) -> UUID:
    subject = uuid4()
    await env.sql(
        "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
        "VALUES (:t, :s, 'MEMBER')",
        t=TENANT_A,
        s=subject,
    )
    await env.sql(
        "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, role) "
        "VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', :r)",
        t=TENANT_A,
        s=subject,
        d=DIRECTORY,
        r=role,
    )
    return subject


# --- The final transaction (R24-01, R24-02) ---


NO_HEARTBEAT = replace(FAST, heartbeat=timedelta(minutes=10))
"""Keeps the receipt unchanged, so a test can tell whether the message was acknowledged."""


async def _waiting_on_a_lock(env: Env) -> bool:
    for _ in range(60):
        rows = await env.sql(
            "SELECT 1 FROM pg_stat_activity WHERE usename = 'spa_worker' "
            "AND wait_event_type = 'Lock'"
        )
        if rows:
            return True
        await asyncio.sleep(0.05)
    return False


async def test_business_rows_are_locked_before_the_outbox_row(env: Env) -> None:
    task = await env.insert(actor=SERVICE)
    await env.sql("INSERT INTO it_effects.subject (id) VALUES (:id)", id=task.outbox_id)
    script = Script()
    consumer = env.consumer({EVENT: handler(script)})
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        await holder.execute(
            text("SELECT 1 FROM it_effects.subject WHERE id = :id FOR UPDATE"),
            {"id": task.outbox_id},
        )
        handling = asyncio.create_task(consumer.handle(message))
        assert await _waiting_on_a_lock(env)
        # Waiting on the business row, the worker holds no lock on the outbox row yet.
        async with connect(env.cluster, "admin", database=DATABASE) as probe, probe.begin():
            await probe.execute(
                text("SELECT 1 FROM spa.outbox WHERE id = :id FOR UPDATE NOWAIT"),
                {"id": task.outbox_id},
            )
        assert script.calls == ["lock_rows"]
    assert await handling == "done"
    assert script.calls == ["lock_rows", "apply"]
    assert await env.sql(
        "SELECT touched FROM it_effects.subject WHERE id = :id", id=task.outbox_id
    ) == [(1,)]


async def _take_over(env: Env, task: Task) -> None:
    await env.expire_lease(task.envelope)
    async with env.store().transaction() as tx:
        loaded = await tx.load(task.envelope.tenant_id, task.envelope.outbox_id)
        assert loaded is not None
        assert await tx.acquire(loaded.task, "newer-worker", timedelta(minutes=5)) is not None


async def test_a_stale_owner_after_preparation_never_enters_a_write_hook(env: Env) -> None:
    # Normal effect: another worker takes over while this one prepares.
    task = await env.insert(actor=SERVICE)

    async def take_over(t: Task, _: Lease) -> None:
        await _take_over(env, t)

    script = Script(during_prepare=take_over)
    consumer = env.consumer({EVENT: handler(script)}, timings=NO_HEARTBEAT)
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await consumer.handle(message) == "lease_lost"
    assert script.calls == ["lock_rows"]
    assert await env.effects(task) == 0 and await env.processed(task) == 0

    # Safe terminal: the actor is revoked and another worker takes over meanwhile.
    clerk = await _new_member(env, "ap_clerk")
    task = await env.insert(actor=(clerk, DIRECTORY))

    async def revoke_and_take_over(t: Task, _: Lease) -> None:
        await env.sql(
            "UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s", s=clerk
        )
        await _take_over(env, t)

    script = Script(during_prepare=revoke_and_take_over)
    consumer = env.consumer({EVENT: handler(script)}, timings=NO_HEARTBEAT)
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await consumer.handle(message) == "lease_lost"
    assert script.calls == ["lock_rows"]  # never on_refused
    assert (
        await env.sql("SELECT 1 FROM it_effects.refusal WHERE outbox_id = :id", id=task.outbox_id)
        == []
    )
    assert (await env.row(task)).status == "PENDING"


async def test_a_failed_effect_rolls_back_and_counts_once(env: Env) -> None:
    task = await env.insert(actor=SERVICE)
    await env.sql("INSERT INTO it_effects.subject (id) VALUES (:id)", id=task.outbox_id)
    script = Script(apply_fails=True)
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await env.consumer({EVENT: handler(script)}).handle(message) == "failed"
    assert script.calls == ["lock_rows", "apply"]
    row = await env.row(task)
    assert (row.failure_count, row.status, row.lease_owner) == (1, "PENDING", None)
    assert await env.effects(task) == 0 and await env.processed(task) == 0


class _CommitUnknown(PostgresWorkerStore):
    """Reports an error at the end of the transaction that finished the task.

    ``committed`` decides what really happened: the commit went through and only its
    reply was lost, or the transaction never committed.
    """

    def __init__(self, env: Env, committed: bool) -> None:
        super().__init__(env.worker)
        self.committed = committed

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresWorkerTransaction]:
        finished: list[bool] = []

        class Tracked(PostgresWorkerTransaction):
            async def finish(self, task: Task, refusal: str | None) -> None:
                await super().finish(task, refusal)
                finished.append(True)

        async with bounded(self._engine) as connection:
            yield Tracked(connection)
            if finished and not self.committed:
                raise ConnectionError("connection lost before commit")
        if finished:
            raise ConnectionError("commit reply lost")


@pytest.mark.parametrize("committed", [False, True])
async def test_an_unknown_final_commit_is_retried_never_counted(env: Env, committed: bool) -> None:
    task = await env.insert(actor=SERVICE)
    await env.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=task.outbox_id)
    store = _CommitUnknown(env, committed)
    consumer = Consumer(store, env.work, env.key, {EVENT: handler()}, open_gate(), NO_HEARTBEAT)
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await consumer.handle(message) == "retry"
    row = await env.row(task)
    assert row.failure_count == 4  # no failure recorded, so no DEAD
    assert row.status == ("DONE" if committed else "PENDING")
    assert await env.effects(task) == (1 if committed else 0)
    assert (
        await env.sql(
            "SELECT 1 FROM spa.poison_obligation WHERE outbox_id = :id", id=task.outbox_id
        )
        == []
    )
    await env.work.delete(message)  # still held by its receipt: never acknowledged


async def test_a_crash_gap_dead_is_acknowledged_only_once_it_is_made(env: Env) -> None:
    task = await env.insert(actor=SERVICE)
    # Five failures recorded, the DEAD transition lost, and a lease still live.
    await env.sql(
        "UPDATE spa.outbox SET failure_count = 5, lease_owner = 'w', lease_gen = 1, "
        "lease_until = clock_timestamp() + interval '5 minutes' WHERE id = :id",
        id=task.outbox_id,
    )
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await env.consumer(timings=NO_HEARTBEAT).handle(message) == "deferred"
    assert (await env.row(task)).status == "PENDING"
    await env.expire_lease(task)
    await env.work.send(message.body, timedelta(minutes=5))
    assert await _one(env) == ["dead"]
    row = await env.row(task)
    assert (row.status, row.lease_owner) == ("DEAD", None)
    assert await env.sql(
        "SELECT replay_count FROM spa.poison_obligation WHERE outbox_id = :id", id=task.outbox_id
    ) == [(0,)]
    assert [(a.action, a.after_state) for a in await env.audits(task)] == [("outbox.dead", "DEAD")]


async def test_the_window_closing_after_triage_takes_no_lease(env: Env) -> None:
    class ClosesAfterTwoReads:
        def __init__(self) -> None:
            self.reads = 0

        async def current(self) -> WindowState:
            # Open on admission, closing by the time a lease would be taken.
            self.reads += 1
            return WindowState.OPEN if self.reads == 1 else WindowState.CLOSING

    task = await env.insert(actor=SERVICE)
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    gate = Gate(ClosesAfterTwoReads(), RunMode.NORMAL)
    assert await env.consumer(gate=gate, timings=NO_HEARTBEAT).handle(message) == "closed"
    row = await env.row(task)
    assert (row.status, row.lease_gen, row.lease_owner) == ("PENDING", 0, None)
    await env.work.delete(message)  # not acknowledged


# --- What counts as a failure (R25-01) ---


async def _at_four_failures(env: Env) -> Any:
    task = await env.insert(actor=SERVICE)
    await env.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=task.outbox_id)
    await env.sql("INSERT INTO it_effects.subject (id) VALUES (:id)", id=task.outbox_id)
    await FastPath(env.work, env.key).publish(task)
    return task


async def _nothing_counted(env: Env, task: Any, message: Any) -> None:
    row = await env.row(task)
    assert (row.failure_count, row.status) == (4, "PENDING")
    assert await env.effects(task) == 0
    assert (
        await env.sql(
            "SELECT 1 FROM spa.poison_obligation WHERE outbox_id = :id", id=task.outbox_id
        )
        == []
    )
    await env.work.delete(message)  # still held by its receipt: never acknowledged


async def test_a_business_lock_timeout_is_retried_not_counted(env: Env) -> None:
    task = await _at_four_failures(env)
    [message] = await env.received()
    script = Script()
    consumer = env.consumer({EVENT: handler(script)}, timings=NO_HEARTBEAT)
    async with connect(env.cluster, "admin", database=DATABASE) as holder, holder.begin():
        # Another transaction holds the business row past the worker's 2 s lock timeout.
        await holder.execute(
            text("SELECT 1 FROM it_effects.subject WHERE id = :id FOR UPDATE"),
            {"id": task.outbox_id},
        )
        assert await consumer.handle(message) == "retry"
    assert script.calls == ["lock_rows"]  # apply never ran
    await _nothing_counted(env, task, message)


async def test_a_statement_timeout_in_apply_is_retried_not_counted(env: Env) -> None:
    task = await _at_four_failures(env)
    [message] = await env.received()
    script = Script(apply_statement="SELECT pg_sleep(3)")  # past the 2 s statement timeout
    consumer = env.consumer({EVENT: handler(script)}, timings=NO_HEARTBEAT)
    assert await consumer.handle(message) == "retry"
    assert script.calls == ["lock_rows", "apply"]
    await _nothing_counted(env, task, message)


class _RenewalFails(PostgresWorkerStore):
    """Every lease renewal hits a broken connection; everything else works."""

    def __init__(self, env: Env) -> None:
        super().__init__(env.worker)

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[PostgresWorkerTransaction]:
        class Broken(PostgresWorkerTransaction):
            async def renew(self, task: Task, grant: Grant, ttl: timedelta) -> bool:
                raise ConnectionError("connection reset")

        async with bounded(self._engine) as connection:
            yield Broken(connection)


async def test_a_renewal_error_before_an_external_call_is_retried_not_counted(env: Env) -> None:
    task = await env.insert(actor=SERVICE)
    reached: list[int] = []

    async def call_outside(_: Task, lease: Lease) -> None:
        async with lease.external_send() as gen:
            reached.append(gen)  # never: the renewal failed first

    script = Script(during_prepare=call_outside)
    consumer = Consumer(
        _RenewalFails(env), env.work, env.key, {EVENT: handler(script)}, open_gate(), NO_HEARTBEAT
    )
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    assert await consumer.handle(message) == "retry"
    assert reached == [] and script.calls == []
    row = await env.row(task)
    assert (row.failure_count, row.status) == (0, "PENDING")
    await env.work.delete(message)  # not acknowledged


async def test_only_a_handler_failure_counts_and_once(env: Env) -> None:
    task = await env.insert(actor=SERVICE)
    await FastPath(env.work, env.key).publish(task)
    [message] = await env.received()
    consumer = env.consumer({EVENT: handler(Script(prepare_fails=True))})
    assert await consumer.handle(message) == "failed"
    assert (await env.row(task)).failure_count == 1


# --- Terminal and post-commit hooks ---


async def _terminals(env: Env, task: Envelope) -> int:
    rows = await env.sql(
        "SELECT count(*) FROM it_effects.terminal WHERE outbox_id = :o", o=task.outbox_id
    )
    return int(rows[0][0])


async def test_on_terminal_runs_once_and_only_on_the_dead_transition(env: Env) -> None:
    task = await env.insert()
    script = Script(prepare_fails=True, terminal=True)
    consumer = env.consumer({EVENT: handler(script)}, timings=RETRY_NOW)
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    for expected in ["failed"] * 4:
        [message] = await env.received()
        assert await consumer.handle(message) == expected
        assert await _terminals(env, task) == 0  # a failure below the limit keeps the run
    [message] = await env.received()
    assert await consumer.handle(message) == "dead"
    assert await _terminals(env, task) == 1
    # Business rows are locked before the outbox row on every failure.
    assert script.calls == ["lock_rows"] * 5 + ["on_terminal"]


async def test_a_crash_gap_dead_runs_on_terminal_with_the_transition(env: Env) -> None:
    task = await env.insert(actor=SERVICE)
    await env.sql("UPDATE spa.outbox SET failure_count = 5 WHERE id = :id", id=task.outbox_id)
    script = Script(terminal=True)
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    [message] = await env.received()
    assert await env.consumer({EVENT: handler(script)}).handle(message) == "dead"
    assert (await env.row(task)).status == "DEAD"
    assert (await _terminals(env, task), script.calls) == (1, ["lock_rows", "on_terminal"])
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    assert await _one(env) == ["duplicate"]  # never a second terminal callback
    assert await _terminals(env, task) == 1


async def test_after_commit_gets_the_applied_value_and_its_failure_keeps_the_outcome(
    env: Env,
) -> None:
    task = await env.insert()
    script = Script(after_commit_fails=True)
    await env.work.send(seal(task, env.key), timedelta(minutes=5))
    [message] = await env.received()
    assert await env.consumer({EVENT: handler(script)}).handle(message) == "done"
    assert script.committed == [("applied", 1)]  # what apply returned, after the commit
    assert ((await env.row(task)).status, await env.effects(task)) == ("DONE", 1)
    assert await env.received() == []  # acknowledged despite the failed publication
