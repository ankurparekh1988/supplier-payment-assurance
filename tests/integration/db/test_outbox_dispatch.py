"""The dispatcher and retention on PostgreSQL 16 and Azurite, as their real logins."""

import asyncio
from dataclasses import replace
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text

from spa.adapters.storage_queue import StorageQueue
from spa.app import dispatch
from spa.app.dispatch import OUTAGE_AFTER, PAGE, Candidate, FastPath
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.queue import QueueMessage, QueueUnavailableError
from spa.app.retention import Pruner
from spa.db.outbox import PostgresDispatchStore
from spa.domain.envelope import open_envelope, seal
from tests.integration.db.outbox_env import (
    CLERK,
    DATABASE,
    SERVICE,
    TENANT_A,
    TENANT_B,
    Env,
    outbox_db,  # noqa: F401 - fixture
    outbox_env,  # noqa: F401 - fixture
)
from tests.integration.db.support import connect, require_database
from tests.integration.queue_support import require_queue
from tests.tokens import DIRECTORY

require_database()
require_queue()
pytestmark = pytest.mark.integration


class FailingQueue:
    """Fails sends whose body is in ``refuse`` (or all), otherwise passes through."""

    def __init__(self, inner: StorageQueue, refuse: set[str] | None = None) -> None:
        self.inner = inner
        self.refuse = refuse

    async def send(self, body: str, ttl: timedelta) -> None:
        if self.refuse is None or body in self.refuse:
            raise QueueUnavailableError("injected")
        await self.inner.send(body, ttl)

    async def receive(self, limit: int, visibility: timedelta) -> list[QueueMessage]:
        return await self.inner.receive(limit, visibility)

    async def hide(self, message: QueueMessage, visibility: timedelta) -> QueueMessage:
        return await self.inner.hide(message, visibility)

    async def delete(self, message: QueueMessage) -> None:
        await self.inner.delete(message)


async def _dead(env: Env, tenant: Any = TENANT_A) -> Any:
    task = await env.insert(tenant, actor=SERVICE)
    await env.sql(
        "UPDATE spa.outbox SET status = 'DEAD', failure_count = 5, "
        "terminal_at = clock_timestamp() WHERE id = :id",
        id=task.outbox_id,
    )
    await env.sql(
        "INSERT INTO spa.poison_obligation (outbox_id, replay_count, tenant_id) "
        "VALUES (:id, 0, :t)",
        id=task.outbox_id,
        t=tenant,
    )
    return task


# --- Sweep ---


async def test_lost_fast_path_is_recovered_by_the_sweep_on_time(env: Env) -> None:
    # LAT-1 functional: database time moved, not wall-clock waiting.
    task = await env.insert()
    assert (await env.dispatcher().run()).published == 0  # not yet due
    task = await env.age(task, 10.9)
    assert (await env.dispatcher().run()).published == 0
    task = await env.age(task, 0.2)
    assert (await env.dispatcher().run()).published == 1
    row = await env.row(task)
    assert (row.status, row.publish_count) == ("PUBLISHED", 1)
    [message] = await env.received()
    assert open_envelope(message.body, env.key) == task
    # Published again only after another 11 minutes.
    assert (await env.dispatcher().run()).published == 0


async def test_dedup_in_one_tenant_never_suppresses_another(env: Env) -> None:
    done = await env.insert(TENANT_A, actor=SERVICE, dedup="it:shared-key")
    await env.sql(
        "INSERT INTO spa.processed_event (tenant_id, dedup_key, outbox_id) VALUES (:t, :d, :o)",
        t=TENANT_A,
        d="it:shared-key",
        o=done.outbox_id,
    )
    other = await env.age(await env.insert(TENANT_B, actor=SERVICE, dedup="it:shared-key"), 12)
    await env.age(done, 12)
    assert (await env.dispatcher().run()).published == 1
    [message] = await env.received()
    assert open_envelope(message.body, env.key).tenant_id == TENANT_B
    assert (await env.row(other)).status == "PUBLISHED"


async def test_a_failing_row_never_starves_the_rest(env: Env) -> None:
    tasks = [await env.age(await env.insert(actor=SERVICE), 20) for _ in range(PAGE + 5)]
    oldest = min(tasks, key=lambda t: (t.created_at, t.outbox_id))
    work = FailingQueue(env.work, {seal(oldest, env.key)})
    report = await env.dispatcher(work=work).run()
    assert (report.published, report.failed) == (PAGE + 4, 1)
    assert (await env.row(oldest)).status == "PENDING"  # nothing recorded for it


async def test_a_failed_or_unknown_send_records_only_the_attempt(env: Env) -> None:
    task = await env.age(await env.insert(), 12)
    report = await env.dispatcher(work=FailingQueue(env.work)).run()
    assert (report.published, report.failed, report.ok) == (0, 1, True)
    row = await env.row(task)
    assert (row.status, row.publish_count, row.last_published_at) == ("PENDING", 0, None)
    assert row.publish_attempted_at is not None
    # Due again after the retry interval, not on the very next run.
    assert (await env.dispatcher().run()).published == 0
    await env.age_attempts(12)
    assert (await env.dispatcher().run()).published == 1


class ChangesAnotherRow(FailingQueue):
    """After the first send, a worker takes a lease on ``other``."""

    def __init__(self, env: Env, other: Any) -> None:
        super().__init__(env.work, set())
        self.env = env
        self.other = other
        self.sent: list[str] = []

    async def send(self, body: str, ttl: timedelta) -> None:
        await super().send(body, ttl)
        self.sent.append(body)
        if len(self.sent) == 1:
            async with self.env.store().transaction() as tx:
                loaded = await tx.load(self.other.tenant_id, self.other.outbox_id)
                assert loaded is not None
                assert await tx.acquire(loaded.task, "w", timedelta(minutes=5)) is not None


async def test_eligibility_is_rechecked_just_before_each_send(env: Env) -> None:
    first = await env.age(await env.insert(actor=SERVICE), 30)
    second = await env.age(await env.insert(actor=SERVICE), 20)
    work = ChangesAnotherRow(env, second)
    report = await env.dispatcher(work=work).run()
    assert (report.published, report.skipped) == (1, 1)
    assert work.sent == [seal(first, env.key)]  # the leased row was never sent
    row = await env.row(second)
    assert (row.publish_count, row.publish_attempted_at) == (0, None)


async def test_rows_that_keep_failing_never_starve_later_runs(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Two rows per run; the two oldest fail every time.
    monkeypatch.setattr(dispatch, "PAGE", 2)
    monkeypatch.setattr(dispatch, "PAGES", 1)
    tasks = [await env.age(await env.insert(actor=SERVICE), 40 - i) for i in range(4)]
    work = FailingQueue(env.work, {seal(t, env.key) for t in tasks[:2]})
    first = await env.dispatcher(work=work).run()
    assert (first.published, first.failed) == (0, 2)
    second = await env.dispatcher(work=work).run()
    assert (second.published, second.failed) == (2, 0)  # the next rows got their turn
    for task in tasks[2:]:
        assert (await env.row(task)).status == "PUBLISHED"
    await env.age_attempts(12)
    third = await env.dispatcher(work=work).run()
    assert (third.published, third.failed) == (0, 2)  # the failing rows are retried


async def test_a_queue_outage_stops_the_run_and_fails_it(env: Env) -> None:
    tasks = [await env.age(await env.insert(actor=SERVICE), 20) for _ in range(OUTAGE_AFTER + 2)]
    report = await env.dispatcher(work=FailingQueue(env.work)).run()
    assert (report.failed, report.ok, report.problems) == (
        OUTAGE_AFTER,
        False,
        ["queue_unavailable"],
    )
    attempted = [(await env.row(t)).publish_attempted_at is not None for t in tasks]
    assert attempted.count(True) == OUTAGE_AFTER  # the rest weren't tried


async def test_a_late_marker_after_done_or_replay_changes_nothing(env: Env) -> None:
    store = PostgresDispatchStore(env.dispatcher_engine)
    finished = await env.age(await env.insert(), 12)
    replayed = await env.age(await env.insert(), 12)
    async with store.transaction() as tx:
        page = {c.envelope.outbox_id: c for c in await tx.candidates(None, PAGE)}
    # Meanwhile one finished and the other moved to a new generation.
    await env.sql(
        "UPDATE spa.outbox SET status = 'DONE', terminal_at = clock_timestamp() WHERE id = :id",
        id=finished.outbox_id,
    )
    await env.sql(
        "UPDATE spa.outbox SET replay_count = 1, replayed_by = :o, replayed_by_tid = :t "
        "WHERE id = :id",
        o=CLERK,
        t=DIRECTORY,
        id=replayed.outbox_id,
    )
    async with store.transaction() as tx:
        assert not await tx.mark_published(page[finished.outbox_id])
        assert not await tx.mark_published(page[replayed.outbox_id])
    row = await env.row(finished)
    assert (row.status, row.publish_count) == ("DONE", 0)
    row = await env.row(replayed)
    assert (row.status, row.publish_count, row.last_published_at) == ("PENDING", 0, None)


async def test_a_marker_needs_the_same_publication_snapshot(env: Env) -> None:
    task = await env.age(await env.insert(), 12)
    store = PostgresDispatchStore(env.dispatcher_engine)
    async with store.transaction() as tx:
        [candidate] = [c for c in await tx.candidates(None, PAGE) if c.envelope == task]
    async with store.transaction() as tx:
        assert await tx.mark_published(candidate)
        assert not await tx.mark_published(candidate)  # a parallel run's duplicate
    assert (await env.row(task)).publish_count == 1


async def test_a_live_lease_is_never_swept(env: Env) -> None:
    task = await env.age(await env.insert(), 12)
    async with env.store().transaction() as tx:
        loaded = await tx.load(task.tenant_id, task.outbox_id)
        assert loaded is not None
        assert await tx.acquire(loaded.task, "w", timedelta(minutes=5)) is not None
    assert (await env.dispatcher().run()).published == 0
    await env.expire_lease(task)
    assert (await env.dispatcher().run()).published == 1


async def test_alerts_are_structured_log_lines(env: Env, caplog: pytest.LogCaptureFixture) -> None:
    task = await env.age(await env.insert(), 50)
    await env.sql("UPDATE spa.outbox SET publish_count = 4 WHERE id = :id", id=task.outbox_id)
    await env.dispatcher().run()
    assert "outbox.alert kind=publish_count_high" in caplog.text
    assert "outbox.alert kind=nonterminal_overdue" in caplog.text


# --- Poison ---


async def test_poison_publish_failure_keeps_dead_and_retries(env: Env) -> None:
    task = await _dead(env)
    report = await env.dispatcher(poison=FailingQueue(env.poison)).run()
    assert (report.poisoned, report.failed) == (0, 1)
    assert (await env.row(task)).status == "DEAD"
    await env.age_attempts(12)
    # A crash after the send but before the marker: one more physical message.
    await env.poison.send(seal(task, env.key), timedelta(minutes=5))
    report = await env.dispatcher().run()
    assert report.poisoned == 1
    assert (await env.row(task)).status == "POISONED"
    obligations = await env.sql(
        "SELECT replay_count, published_at IS NOT NULL FROM spa.poison_obligation "
        "WHERE outbox_id = :id",
        id=task.outbox_id,
    )
    assert obligations == [(0, True)]
    messages = await env.received(env.poison)
    assert len(messages) == 2
    assert {open_envelope(m.body, env.key) for m in messages} == {task}
    assert (await env.dispatcher().run()).poisoned == 0  # published once, logically


async def test_an_old_generation_obligation_never_poisons_a_replayed_row(env: Env) -> None:
    task = await _dead(env)
    await env.sql(
        "UPDATE spa.outbox SET status = 'PENDING', failure_count = 0, terminal_at = NULL, "
        "replay_count = 1, replayed_by = :o, replayed_by_tid = :t WHERE id = :id",
        o=CLERK,
        t=DIRECTORY,
        id=task.outbox_id,
    )
    assert (await env.dispatcher().run()).poisoned == 1
    row = await env.row(task)
    assert (row.status, row.replay_count) == ("PENDING", 1)
    [message] = await env.received(env.poison)
    assert open_envelope(message.body, env.key).replay_count == 0  # its own generation


async def test_the_dispatcher_sees_metadata_only(env: Env) -> None:
    async with env.dispatcher_engine.connect() as connection:
        for statement in (
            "SELECT subject_id FROM spa.outbox",
            "SELECT actor_oid FROM spa.outbox",
            "SELECT 1 FROM spa.membership",
            "SELECT 1 FROM spa.audit_event",
            "SELECT outbox_id FROM spa.processed_event",
            "DELETE FROM spa.outbox",
            "UPDATE spa.outbox SET failure_count = 0",
        ):
            async with connection.begin():
                with pytest.raises(Exception, match="permission denied"):
                    await connection.execute(text(statement))


async def test_candidates_and_obligations_carry_their_snapshot(env: Env) -> None:
    task = await env.age(await env.insert(), 12)
    store = PostgresDispatchStore(env.dispatcher_engine)
    async with store.transaction() as tx:
        found = [c for c in await tx.candidates(None, PAGE) if c.envelope == task]
    assert found == [Candidate(task, 0, None, None, task.created_at)]
    dead = await _dead(env, TENANT_B)
    async with store.transaction() as tx:
        [obligation] = await tx.obligations(None, PAGE)
    assert (obligation.envelope, obligation.attempted_at) == (dead, None)


async def test_poison_pages_past_the_first_page_and_rotates_failures(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(dispatch, "PAGE", 2)
    tasks = [await _dead(env) for _ in range(5)]
    assert (await env.dispatcher().run()).poisoned == 5
    assert {(await env.row(t)).status for t in tasks} == {"POISONED"}

    monkeypatch.setattr(dispatch, "PAGES", 1)
    more = [await _dead(env) for _ in range(4)]
    poison = FailingQueue(env.poison, {seal(t, env.key) for t in more[:2]})
    assert (await env.dispatcher(poison=poison).run()).poisoned == 0
    assert (await env.dispatcher(poison=poison).run()).poisoned == 2
    assert [(await env.row(t)).status for t in more] == ["DEAD", "DEAD", "POISONED", "POISONED"]


async def _hold_row_lock(env: Env, task: Any) -> Any:
    holder = connect(env.cluster, "admin", database=DATABASE)
    connection = await holder.__aenter__()
    await connection.begin()
    await connection.execute(
        text("SELECT 1 FROM spa.outbox WHERE id = :id FOR UPDATE"), {"id": task.outbox_id}
    )
    return holder, connection


async def test_poison_marking_locks_the_row_before_its_obligation(env: Env) -> None:
    task = await _dead(env)
    store = PostgresDispatchStore(env.dispatcher_engine)
    async with store.transaction() as tx:
        [obligation] = await tx.obligations(None, PAGE)
    holder, held = await _hold_row_lock(env, task)  # e.g. a replay in progress
    try:

        async def mark() -> bool:
            async with store.transaction() as tx:
                return await tx.mark_poisoned(obligation)

        marking = asyncio.create_task(mark())
        await asyncio.sleep(0.3)
        assert not marking.done()  # waiting for the row
        # While it waits, it holds nothing on the obligation.
        async with connect(env.cluster, "admin", database=DATABASE) as probe, probe.begin():
            await probe.execute(
                text("SELECT 1 FROM spa.poison_obligation WHERE outbox_id = :id FOR UPDATE NOWAIT"),
                {"id": task.outbox_id},
            )
    finally:
        await held.commit()
        await holder.__aexit__(None, None, None)
    assert await marking
    assert (await env.row(task)).status == "POISONED"


# --- Retention ---


async def _terminal(env: Env, days: float, status: str = "DONE", tenant: Any = TENANT_A) -> Any:
    task = await env.insert(tenant, actor=SERVICE)
    await env.sql(
        "INSERT INTO spa.processed_event (tenant_id, dedup_key, outbox_id) VALUES (:t, :d, :o)",
        t=tenant,
        d=task.dedup_key,
        o=task.outbox_id,
    )
    await env.sql(
        "UPDATE spa.outbox SET status = :s, terminal_at = clock_timestamp() - "
        "make_interval(secs => :age) WHERE id = :id",
        s=status,
        age=days * 86400,
        id=task.outbox_id,
    )
    return task


def _pruner(env: Env) -> Pruner:
    return Pruner(env.pruner_store(), Gate(LocalOpenWindow(), RunMode.NORMAL))


async def test_prune_ages_from_terminal_time_at_the_45_day_boundary(env: Env) -> None:
    old = await _terminal(env, 45.001)
    young = await _terminal(env, 44.99)
    created_long_ago = await env.age(await _terminal(env, 1), 60 * 24 * 90)
    await _pruner(env).run()
    assert await env.row(old) is None and await env.processed(old) == 0
    assert await env.row(young) is not None
    assert await env.row(created_long_ago) is not None  # old, but finished yesterday


async def test_prune_keeps_rows_with_any_remaining_obligation(env: Env) -> None:
    unpublished = await _dead(env)
    recent = await _dead(env)
    expired = await _dead(env)
    for task, published_days in ((recent, 29), (expired, 31)):
        await env.sql(
            "UPDATE spa.poison_obligation SET published_at = clock_timestamp() - "
            "make_interval(days => :d) WHERE outbox_id = :id",
            d=published_days,
            id=task.outbox_id,
        )
    for task in (unpublished, recent, expired):
        await env.sql(
            "UPDATE spa.outbox SET terminal_at = clock_timestamp() - interval '60 days' "
            "WHERE id = :id",
            id=task.outbox_id,
        )
    await _pruner(env).run()
    assert await env.row(unpublished) is not None
    assert await env.row(recent) is not None
    assert await env.row(expired) is None
    assert (
        await env.sql(
            "SELECT 1 FROM spa.poison_obligation WHERE outbox_id = :id", id=expired.outbox_id
        )
        == []
    )


async def test_prune_skips_a_row_another_transaction_holds(env: Env) -> None:
    task = await _dead(env)
    await env.sql(
        "UPDATE spa.poison_obligation SET published_at = clock_timestamp() - interval '31 days' "
        "WHERE outbox_id = :id",
        id=task.outbox_id,
    )
    await env.sql(
        "UPDATE spa.outbox SET terminal_at = clock_timestamp() - interval '60 days' WHERE id = :id",
        id=task.outbox_id,
    )
    holder, held = await _hold_row_lock(env, task)  # a replay or poison marker in progress
    try:
        pruned = await _pruner(env).run()
    finally:
        await held.commit()
        await holder.__aexit__(None, None, None)
    assert (pruned.obligations, pruned.rows) == (0, 0)  # neither the row nor its obligation
    assert await env.row(task) is not None
    pruned = await _pruner(env).run()
    assert (pruned.obligations, pruned.rows) == (1, 1)
    assert await env.row(task) is None


async def test_a_replayed_row_is_not_terminal_and_is_kept(env: Env) -> None:
    task = await _terminal(env, 60, status="DEAD")
    await env.sql("DELETE FROM spa.processed_event WHERE outbox_id = :id", id=task.outbox_id)
    await env.sql(
        "UPDATE spa.outbox SET status = 'PENDING', terminal_at = NULL, replay_count = 1, "
        "replayed_by = :o, replayed_by_tid = :t WHERE id = :id",
        o=CLERK,
        t=DIRECTORY,
        id=task.outbox_id,
    )
    await _pruner(env).run()
    assert await env.row(task) is not None


async def test_prune_stays_in_each_tenant_and_a_pruned_message_is_rejected(env: Env) -> None:
    a = await _terminal(env, 50, tenant=TENANT_A)
    b = await _terminal(env, 50, tenant=TENANT_B)
    store = env.pruner_store()
    async with store.transaction() as tx:
        pruned = await tx.prune_tenant(TENANT_A, 100)
    assert pruned.rows >= 1
    assert await env.row(a) is None and await env.row(b) is not None
    await env.work.send(seal(replace(a), env.key), timedelta(minutes=5))
    consumer = env.consumer()
    assert [await consumer.handle(m) for m in await env.received()] == ["missing"]


async def test_the_terminal_columns_are_consistent(env: Env) -> None:
    task = await env.insert()
    for statement in (
        "UPDATE spa.outbox SET status = 'DONE' WHERE id = :id",
        "UPDATE spa.outbox SET terminal_at = now() WHERE id = :id",
        "UPDATE spa.outbox SET replay_count = 1, replayed_by = :o WHERE id = :id",
    ):
        with pytest.raises(Exception, match="violates check constraint"):
            await env.sql(statement, id=task.outbox_id, o=CLERK)


async def test_fast_path_reports_failure_without_raising(env: Env) -> None:
    task = await env.insert()
    assert await FastPath(FailingQueue(env.work), env.key).publish(task) == "failed"
