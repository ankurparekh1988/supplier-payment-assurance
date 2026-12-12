"""Outbox rules that need no database: the startup gate, actor checks, lease and loop."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from spa.app.authz import Permission
from spa.app.lifecycle import (
    STARTUP_JOBS,
    Gate,
    Job,
    LocalOpenWindow,
    RunMode,
    UnconfiguredWindow,
    WindowClosedError,
    WindowState,
    allowed,
    window_provider,
)
from spa.app.queue import QueueMessage
from spa.app.tasks import (
    Consumer,
    Grant,
    Handler,
    HumanActor,
    Lease,
    LeaseLostError,
    LoadedRow,
    ServiceActor,
    Task,
    refusal_for,
)
from spa.domain.envelope import Envelope, seal
from spa.worker.consume import consume

OID = UUID("20000000-0000-4000-8000-000000000001")
TID = UUID("10000000-0000-4000-8000-000000000001")
TASK = Task(
    Envelope(
        UUID("11111111-1111-4111-8111-111111111111"),
        UUID("22222222-2222-4222-8222-222222222222"),
        "it_effect",
        "k",
        datetime(2026, 12, 1, tzinfo=UTC),
        0,
    ),
    None,
    HumanActor(OID, TID),
)


# --- Startup gate (WIN-4 allow-list; lifecycle itself is SPA-12) ---


@pytest.mark.parametrize("state", list(WindowState))
@pytest.mark.parametrize("mode", list(RunMode))
@pytest.mark.parametrize("job", list(Job))
def test_every_state_mode_and_job(state: WindowState, mode: RunMode, job: Job) -> None:
    if mode is RunMode.STARTUP:
        expected = state in (WindowState.OPEN, WindowState.RESTORING) and job in STARTUP_JOBS
    else:
        expected = state is WindowState.OPEN and job not in STARTUP_JOBS
    assert allowed(state, mode, job) is expected


def test_a_restore_runs_only_maintenance_republish_and_freshness() -> None:
    permitted = {j for j in Job if allowed(WindowState.RESTORING, RunMode.STARTUP, j)}
    assert permitted == {Job.MAINTENANCE_REPUBLISH, Job.UKSL_FRESHNESS}
    for job in (Job.CONSUME, Job.PRUNE, Job.REPLAY, Job.FAIL, Job.POISON_PUBLISH):
        assert not allowed(WindowState.RESTORING, RunMode.STARTUP, job)
    assert not allowed(WindowState.OPEN, RunMode.STARTUP, Job.PRUNE)


@pytest.mark.parametrize("state", ["OPEN", None, object()])
def test_an_unknown_state_refuses(state: object) -> None:
    assert not any(allowed(state, mode, job) for mode in RunMode for job in Job)


@pytest.mark.parametrize("unknown", ["NORMAL", "consume", None, object()])
def test_an_unknown_mode_or_job_refuses_even_when_open(unknown: object) -> None:
    assert not any(allowed(WindowState.OPEN, unknown, job) for job in Job)
    assert not any(allowed(WindowState.OPEN, mode, unknown) for mode in RunMode)


async def test_a_refusal_names_only_known_values() -> None:
    class Odd:
        async def current(self) -> object:
            return "<secret-ish value>"

    with pytest.raises(WindowClosedError) as refused:
        await Gate(Odd(), RunMode.NORMAL).check(Job.CONSUME)  # type: ignore[arg-type]
    assert str(refused.value) == "consume not allowed in unknown (NORMAL)"


async def test_an_unreadable_or_unconfigured_state_closes_the_gate() -> None:
    for provider in (UnconfiguredWindow(), window_provider(None), window_provider("open")):
        with pytest.raises(WindowClosedError):
            await Gate(provider, RunMode.NORMAL).check(Job.CONSUME)
    await Gate(window_provider("local-open"), RunMode.NORMAL).check(Job.CONSUME)
    assert isinstance(window_provider("local-open"), LocalOpenWindow)


# --- Who may cause a task ---


def _handler(permission: Permission | None) -> Handler:
    async def unused(*_: Any) -> Any:
        raise AssertionError

    return Handler("it_effect", permission, frozenset({"svc"}), unused, unused)


def test_a_human_needs_a_live_role_with_the_permission() -> None:
    handler = _handler(Permission.INVOICE_REGISTER)
    actor = HumanActor(OID, TID)
    assert refusal_for(handler, actor, frozenset({"ap_clerk"})) is None
    assert refusal_for(handler, actor, frozenset({"ap_clerk", "admin"})) is None
    assert refusal_for(handler, actor, frozenset()) == "actor_revoked"
    assert refusal_for(handler, actor, frozenset({"assurance_analyst"})) == "unauthorized"
    assert refusal_for(handler, actor, frozenset({"made_up"})) == "unauthorized"
    assert refusal_for(_handler(None), actor, frozenset({"admin"})) == "unauthorized"


def test_a_service_runs_only_the_handlers_that_name_it() -> None:
    handler = _handler(Permission.INVOICE_REGISTER)
    assert refusal_for(handler, ServiceActor("svc"), frozenset()) is None
    assert refusal_for(handler, ServiceActor("other"), frozenset()) == "unauthorized"


def test_the_actor_is_never_shown() -> None:
    assert str(OID) not in repr(TASK) and str(TID) not in repr(HumanActor(OID, TID))


# --- Lease ---


class _Store:
    def __init__(self, results: list[bool]) -> None:
        self.results = results
        self.renewals = 0

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        store = self

        class _Tx:
            async def renew(self, task: Task, grant: Grant, ttl: timedelta) -> bool:
                store.renewals += 1
                return store.results.pop(0)

        yield _Tx()


async def test_a_lost_lease_stays_lost_and_stops_external_sends() -> None:
    store = _Store([True, False])
    lease = Lease(store, TASK, Grant("w", 3), timedelta(minutes=5))
    async with lease.external_send() as gen:
        assert gen == 3
    with pytest.raises(LeaseLostError):
        async with lease.external_send():
            pytest.fail("sent without a lease")
    assert lease.lost
    with pytest.raises(LeaseLostError):
        await lease.renew()
    assert store.renewals == 2  # no further database call once lost


# --- Receive loop ---


class _Queue:
    def __init__(self, batches: list[list[QueueMessage]]) -> None:
        self.batches = batches
        self.receives = 0

    async def receive(self, limit: int, visibility: timedelta) -> list[QueueMessage]:
        assert limit == 1  # one at a time: nothing waits hidden behind a long handler
        self.receives += 1
        return self.batches.pop(0) if self.batches else []


class _Consumer:
    def __init__(self, stop: asyncio.Event, stop_after: int, open_: bool = True) -> None:
        self.seen: list[str] = []
        self.stop = stop
        self.stop_after = stop_after
        self.open = open_

    async def admitted(self) -> bool:
        return self.open

    async def handle(self, message: QueueMessage) -> str:
        self.seen.append(message.id)
        if len(self.seen) == self.stop_after:
            self.stop.set()
        return "done"


def _messages(*ids: str) -> list[QueueMessage]:
    return [QueueMessage(i, "r", "b", 1) for i in ids]


async def test_the_loop_stops_after_the_current_message() -> None:
    stop = asyncio.Event()
    consumer = _Consumer(stop, stop_after=2)
    queue = _Queue([_messages("a"), _messages("b"), _messages("c")])
    handled = await consume(consumer, queue, stop, timedelta(seconds=30))  # type: ignore[arg-type]
    assert (handled, consumer.seen) == (2, ["a", "b"])


async def test_once_makes_one_pass() -> None:
    stop = asyncio.Event()
    consumer = _Consumer(stop, stop_after=99)
    queue = _Queue([_messages("a"), _messages("b")])
    handled = await consume(consumer, queue, stop, timedelta(seconds=30), once=True)  # type: ignore[arg-type]
    assert (handled, consumer.seen) == (1, ["a"])


async def test_drain_takes_messages_until_the_queue_is_empty() -> None:
    stop = asyncio.Event()
    consumer = _Consumer(stop, stop_after=99)
    queue = _Queue([_messages("a"), _messages("b"), _messages("c")])
    handled = await consume(consumer, queue, stop, timedelta(seconds=30), drain=True)  # type: ignore[arg-type]
    assert (handled, consumer.seen, queue.receives) == (3, ["a", "b", "c"], 4)


async def test_drain_ends_when_asked_to_stop() -> None:
    stop = asyncio.Event()
    consumer = _Consumer(stop, stop_after=1)
    queue = _Queue([_messages("a"), _messages("b")])
    handled = await consume(consumer, queue, stop, timedelta(seconds=30), drain=True)  # type: ignore[arg-type]
    assert (handled, consumer.seen) == (1, ["a"])


async def test_drain_ends_when_the_window_refuses() -> None:
    stop = asyncio.Event()
    consumer = _Consumer(stop, stop_after=99, open_=False)
    queue = _Queue([_messages("a")])
    handled = await consume(consumer, queue, stop, timedelta(seconds=30), drain=True)  # type: ignore[arg-type]
    assert (handled, queue.receives) == (0, 0)


async def test_a_refused_window_receives_nothing() -> None:
    stop = asyncio.Event()
    consumer = _Consumer(stop, stop_after=99, open_=False)
    queue = _Queue([_messages("a")])
    handled = await consume(consumer, queue, stop, timedelta(seconds=30), once=True)  # type: ignore[arg-type]
    assert (handled, queue.receives) == (0, 0)


# --- Ordering: queue calls only after the transaction ends ---


class _OrderedStore:
    def __init__(
        self,
        row: LoadedRow,
        log: list[str],
        commit_fails: bool = False,
        dead_made: bool = True,
    ) -> None:
        self.row = row
        self.log = log
        self.commit_fails = commit_fails
        self.dead_made = dead_made

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        log = self.log
        row = self.row
        dead_made = self.dead_made

        class _Tx:
            async def load(self, tenant_id: UUID, outbox_id: UUID) -> LoadedRow:
                return row

            async def audit(self, *args: Any, **kwargs: Any) -> None:
                log.append("audit")

            async def complete_dead(self, task: Task) -> bool:
                log.append("dead")
                return dead_made

        yield _Tx()
        if self.commit_fails:
            raise ConnectionError("commit outcome unknown")
        log.append("commit")


class _OrderedQueue:
    def __init__(self, log: list[str]) -> None:
        self.log = log

    async def delete(self, message: QueueMessage) -> None:
        self.log.append("delete")

    async def hide(self, message: QueueMessage, visibility: timedelta) -> QueueMessage:
        self.log.append("hide")
        return message


KEY = bytes(range(32))


def _loaded(**changes: Any) -> LoadedRow:
    values: dict[str, Any] = {
        "task": TASK,
        "status": "PENDING",
        "failure_count": 0,
        "processed": False,
        "lease_remaining": None,
    }
    values.update(changes)
    return LoadedRow(**values)


@pytest.mark.parametrize(
    ("row", "body_envelope", "expected", "log"),
    [
        (
            _loaded(),
            replace(TASK.envelope, dedup_key="other"),
            "mismatch",
            ["audit", "commit", "delete"],
        ),
        (_loaded(failure_count=5), TASK.envelope, "dead", ["dead", "audit", "commit", "delete"]),
        (
            # A crash-gap row whose lease is still live waits; nothing is made DEAD yet.
            _loaded(failure_count=5, lease_remaining=timedelta(minutes=2)),
            TASK.envelope,
            "deferred",
            ["commit", "hide"],
        ),
        (
            _loaded(lease_remaining=timedelta(minutes=2)),
            TASK.envelope,
            "deferred",
            ["commit", "hide"],
        ),
        (_loaded(status="DONE"), TASK.envelope, "duplicate", ["commit", "delete"]),
    ],
)
async def test_queue_calls_follow_the_commit(
    row: LoadedRow, body_envelope: Envelope, expected: str, log: list[str]
) -> None:
    seen: list[str] = []
    consumer = Consumer(
        _OrderedStore(row, seen),
        _OrderedQueue(seen),  # type: ignore[arg-type]
        KEY,
        {},
        Gate(LocalOpenWindow(), RunMode.NORMAL),
    )
    message = QueueMessage("m", "r", seal(body_envelope, KEY), 1)
    assert await consumer.handle(message) == expected
    assert seen == log


async def test_an_unknown_commit_outcome_deletes_nothing() -> None:
    seen: list[str] = []
    store = _OrderedStore(_loaded(), seen, commit_fails=True)
    consumer = Consumer(
        store,
        _OrderedQueue(seen),  # type: ignore[arg-type]
        KEY,
        {},
        Gate(LocalOpenWindow(), RunMode.NORMAL),
    )
    message = QueueMessage("m", "r", seal(replace(TASK.envelope, dedup_key="other"), KEY), 1)
    assert await consumer.handle(message) == "retry"
    assert seen == ["audit"]


async def test_a_dead_transition_not_made_here_is_never_acknowledged() -> None:
    seen: list[str] = []
    store = _OrderedStore(_loaded(failure_count=5), seen, dead_made=False)
    consumer = Consumer(
        store,
        _OrderedQueue(seen),  # type: ignore[arg-type]
        KEY,
        {},
        Gate(LocalOpenWindow(), RunMode.NORMAL),
    )
    message = QueueMessage("m", "r", seal(TASK.envelope, KEY), 1)
    assert await consumer.handle(message) == "retry"
    assert seen == ["dead", "commit"]  # no audit, no delete, no hide


async def test_a_closed_window_never_validates_or_deletes() -> None:
    seen: list[str] = []
    consumer = Consumer(
        _OrderedStore(_loaded(), seen),
        _OrderedQueue(seen),  # type: ignore[arg-type]
        KEY,
        {},
        Gate(UnconfiguredWindow(), RunMode.NORMAL),
    )
    for body in ("not an envelope", seal(TASK.envelope, KEY)):
        assert await consumer.handle(QueueMessage("m", "r", body, 1)) == "closed"
    assert seen == []
