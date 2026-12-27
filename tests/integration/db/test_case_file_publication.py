"""The case file's fenced steps and publication under the real ``spa_worker`` login (AC8, AC9).

A run is claimed through the real API and worker. Its run event is then delivered with
the handler's ``prepare`` replaced by the steps under test, followed by today's close, so
each test drives the start and candidate steps exactly as the runner will: through the
consumer's own ``Lease``, between the lease's renewals.
"""

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text

from spa.app.case_file import (
    Candidate,
    CaseFileSteps,
    Registration,
    RunRecord,
    RunUsage,
    StepOutcome,
)
from spa.app.investigations import RUN, RunRequest, RunResult
from spa.app.queue import QueueMessage
from spa.app.spend_runs import Runs, Takeover
from spa.app.tasks import Consumer, Handler, HandlerFailedError, Lease, LeaseLostError, Task
from spa.db.case_file import PostgresCaseFiles, lock_case_shared
from spa.db.cases import case_lock_key
from spa.db.investigations import PostgresInvestigations
from spa.domain.envelope import seal
from spa.testing.ledger_memory import RemoteCallInTransactionError
from tests.integration.db.case_env import (
    GATE,
    builder,
    decide,
    decide_in,
    line,
    published,
    redetect,
)
from tests.integration.db.case_file_env import Running, as_role, digest, requested
from tests.integration.db.ingest_env import (  # noqa: F401
    DATABASE,
    TENANT_A,
    ingest_db,
    open_env,
)
from tests.integration.db.people import ANALYST, seed_people
from tests.integration.db.support import Cluster, connect, require_database, run
from tests.integration.db.test_investigations import (  # noqa: F401
    KEY,
    NO_HEARTBEAT,
    THREE_CASES,
    Built,
    Inv,
    _admin_fail,
    _build,
    _GuardedStore,
    inv,
)

require_database()
pytestmark = pytest.mark.integration

Body = Callable[[Task, Lease], Awaitable[None]]
STEPS = CaseFileSteps(PostgresInvestigations.of, PostgresCaseFiles.of)
USAGE = RunUsage("gpt-5.4-mini-2026-03-17", 1, 2, 900, 300, 120, 4_000, 3_100, 1_250)


@pytest.fixture
def built(cluster: Cluster, ingest_db: str) -> Built:  # noqa: F811
    """A fresh world for each test, so a rebuild or head move changes nothing for the next."""

    async def build() -> Built:
        async with open_env(cluster) as env:
            await seed_people(cluster)
            return Built(await _build(env, THREE_CASES, TENANT_A), [])

    fresh: Built = run(build())
    return fresh


@pytest.fixture
def cf(inv: Inv) -> Inv:  # noqa: F811
    """The investigation environment, once per test."""
    return inv


def record(r: Running, **changes: Any) -> RunRecord:
    """The binding the runner would persist for ``r``'s running attempt."""
    row = r.row
    values: dict[str, Any] = {
        "tenant_id": row.tenant_id, "investigation_id": row.id, "run_no": row.run_no,
        "attempt": row.attempt, "run_id": r.rid, "case_id": row.case_id,
        "revision_no": r.head.revision_no, "requester_directory": row.requester_directory,
        "requester_oid": row.requester_oid, "case_status": r.head.status,
        "case_version": r.head.version, "build_id": r.head.build_id,
        "build_generation": r.head.generation, "ledger_generation": 1,
        "approval_digest": digest(f"approval:{r.rid}"), "prompt_version": "dup-investigate/1",
        "deployment": "synthetic-chat", "restricted_class": "STANDARD",
    }  # fmt: skip
    values.update(changes)
    return RunRecord(**values)


def candidate(r: Running) -> Candidate:
    """A small valid candidate with one registration."""
    return Candidate(
        assessment="undetermined",
        claims=[{"type": "member_count", "ref": "c1", "text": "The case has 2 members."}],
        reasoning=[],
        missing=[{"code": "invoice_reference", "subject": "c1"}],
        next_steps=[],
        limitations=[],
        model=USAGE.model or "",
        prompt_version="dup-investigate/1",
        generated_at=datetime.now(UTC),
        draft={"schema": "draft/2"},
        manifest={"entries": []},
        candidate_digest=digest(f"candidate:{r.rid}"),
        registrations=(
            Registration(
                f"ev1:{digest(f'case:{r.rid}')}",
                "case",
                (1,),
                {"case": "c1"},
                {"n": 2},
                {},
                "SYNTHETIC",
            ),
        ),
    )


@dataclass
class Drive:
    """What a driven run event saw."""

    outcomes: list[object] = field(default_factory=list)
    delivered: list[str] = field(default_factory=list)


async def claimed(cf: Inv, case_id: UUID | None = None) -> Running:
    """Request a case and deliver its request event: the run is claimed and RUNNING."""
    r = await requested(cf, case_id)
    assert await cf.deliver(await cf.selected(r.row.case_id)) == ["done"]
    row = await cf.row(r.row.case_id)
    assert row.state == "RUNNING"
    return replace(r, row=row)


async def drive(cf: Inv, r: Running, body: Body, *, close: bool = True) -> Drive:
    """Deliver ``r``'s run event with ``body`` run first in ``prepare``, then today's close."""
    seen = Drive()

    def wrap(handler: Handler) -> Handler:
        if handler.event_type != RUN:
            return handler

        async def prepare(task: Task, lease: Lease) -> object:
            await body(task, lease)
            return await handler.prepare(task, lease) if close else None

        return replace(handler, prepare=prepare)

    cf.wrap = wrap
    try:
        seen.delivered = await cf.deliver(await cf.selected(r.row.case_id))
    finally:
        cf.wrap = None
    return seen


def start(r: Running, into: list[object], **changes: Any) -> Body:
    """A body that runs the start step and keeps its outcome."""

    async def body(task: Task, lease: Lease) -> None:
        rec = record(r, **changes)
        into.append(await lease.fenced_step(lambda scope: STEPS.start(task, scope, rec)))

    return body


def start_then_candidate(r: Running, into: list[object], between: Body | None = None) -> Body:
    """A body that runs the start step, then ``between``, then the candidate step."""

    async def body(task: Task, lease: Lease) -> None:
        rec = record(r)
        into.append(await lease.fenced_step(lambda scope: STEPS.start(task, scope, rec)))
        if between is not None:
            await between(task, lease)
        draft = candidate(r)
        into.append(
            await lease.fenced_step(lambda scope: STEPS.candidate(task, scope, r.rid, draft, USAGE))
        )

    return body


async def _run_row(cf: Inv, r: Running) -> Any:
    [row] = await cf.sql("SELECT * FROM spa.agent_run WHERE run_id = :r", r=r.rid)
    return row


async def _drafts(cf: Inv, r: Running) -> list[Any]:
    return await cf.sql(
        "SELECT status, candidate_digest FROM spa.case_file_draft WHERE run_id = :r", r=r.rid
    )


# --- The case lock ----------------------------------------------------------------------


async def test_case_lock_for_share_under_the_real_worker_login(cf: Inv) -> None:
    case_id = cf.cases_a[0].id
    async with as_role(cf, "spa_worker", oid=ANALYST) as worker:
        assert await lock_case_shared(worker, TENANT_A, case_id)
        async with as_role(cf, "spa_worker") as other:
            with pytest.raises(Exception) as caught:
                await other.execute(
                    text("SELECT id FROM spa.review_case WHERE id = :c FOR UPDATE NOWAIT"),
                    {"c": case_id},
                )
            assert "55P03" in repr(caught.value) or "could not obtain lock" in str(caught.value)
        async with as_role(cf, "spa_worker") as other:
            [(taken,)] = await other.execute(
                text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": case_lock_key(TENANT_A)}
            )
            assert taken is False  # a build's exclusive lock waits
        async with as_role(cf, "spa_worker") as other:
            assert await lock_case_shared(other, TENANT_A, case_id)  # readers share it


# --- The fenced step -------------------------------------------------------------------


class _RecordingStore(_GuardedStore):
    """The guarded worker store, logging the outbox operations of each transaction."""

    log: list[str]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        self.log.append("begin")
        async with super().transaction() as tx:
            yield _Recorded(tx, self.log)
        self.log.append("end")


class _Recorded:
    def __init__(self, tx: Any, log: list[str]) -> None:
        self._tx, self._log = tx, log

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._tx, name)
        if name not in {"lock_actor", "fence", "finish", "use_service_context"}:
            return attr

        async def call(*args: Any, **kwargs: Any) -> Any:
            self._log.append(name)
            return await attr(*args, **kwargs)

        return call


async def test_fenced_step_takes_locks_in_consumer_order_and_never_finishes(cf: Inv) -> None:
    r = await claimed(cf)
    log: list[str] = []
    statuses: list[str] = []
    store = _RecordingStore(cf.data.worker)
    store.log = log

    def wrap(handler: Handler) -> Handler:
        if handler.event_type != RUN:
            return handler

        async def lock_rows(task: Task, scope: Any) -> None:
            log.append("lock_rows")
            assert handler.lock_rows is not None
            await handler.lock_rows(task, scope)

        async def prepare(task: Task, lease: Lease) -> object:
            async def step(scope: Any) -> None:
                log.append("step")

            log.append("fenced")
            await lease.fenced_step(step)
            log.append("after")
            [row] = await cf.sql(
                "SELECT status FROM spa.outbox WHERE id = :i", i=task.envelope.outbox_id
            )
            statuses.append(row.status)
            return None

        return replace(handler, prepare=prepare, lock_rows=lock_rows)

    cf.wrap = wrap
    try:
        consumer = Consumer(store, cf.queue, KEY, cf.handlers(), GATE, NO_HEARTBEAT)
        envelope = await cf.selected(r.row.case_id)
        message = QueueMessage("m", "r", seal(envelope, KEY), 1)
        assert await consumer.handle(message) == "done"
    finally:
        cf.wrap = None
    fenced = log[log.index("fenced") + 1 : log.index("after")]
    assert fenced == ["begin", "lock_actor", "lock_rows", "fence", "step", "end"]
    assert statuses == ["PENDING"]  # still leased, not DONE: the step never finished it


async def test_fenced_step_refuses_a_lost_lease(cf: Inv) -> None:
    r = await claimed(cf)
    ran: list[str] = []
    lost: list[bool] = []

    async def body(task: Task, lease: Lease) -> None:
        await cf.sql(
            "UPDATE spa.outbox SET lease_gen = lease_gen + 1 WHERE id = :i",
            i=task.envelope.outbox_id,
        )

        async def step(scope: Any) -> None:
            ran.append("step")

        with pytest.raises(LeaseLostError):
            await lease.fenced_step(step)
        lost.append(lease.lost)

    seen = await drive(cf, r, body, close=False)
    assert ran == [] and lost == [True]
    assert seen.delivered == ["lease_lost"]


async def test_fenced_step_makes_no_ledger_or_network_call(cf: Inv) -> None:
    r = await claimed(cf)
    inside: list[str] = []

    async def body(task: Task, lease: Lease) -> None:
        store = cf.ledger.store
        before = (store.transactions, store._version, list(cf.queue.sent))

        async def step(scope: Any) -> None:
            try:
                await store.get(["probe"])
            except RemoteCallInTransactionError:
                inside.append("guarded")

        await lease.fenced_step(step)
        assert (store.transactions, store._version, list(cf.queue.sent)) == before

    await drive(cf, r, body, close=False)
    assert inside == ["guarded"]  # the step runs inside the database transaction only


# --- The start and candidate steps -----------------------------------------------------


async def test_start_step_persists_the_binding_with_case_version_and_approval(cf: Inv) -> None:
    r = await claimed(cf)
    outcomes: list[object] = []
    await drive(cf, r, start(r, outcomes))
    assert outcomes == [StepOutcome.STARTED]
    row = await _run_row(cf, r)
    expected = record(r)
    assert (row.case_version, row.approval_digest, row.runner_outcome) == (
        r.head.version, expected.approval_digest, None,
    )  # fmt: skip
    assert (row.build_id, row.build_generation, row.revision_no) == (
        r.head.build_id, r.head.generation, r.head.revision_no,
    )  # fmt: skip
    # The same approval on the case's next run, a new execution: refused, nothing written.
    again = await claimed(cf, r.row.case_id)
    assert again.row.run_no == 2
    reused: list[object] = []
    await drive(cf, again, start(again, reused, approval_digest=expected.approval_digest))
    assert reused == [StepOutcome.APPROVAL_USED]
    assert await cf.sql("SELECT 1 FROM spa.agent_run WHERE run_id = :r", r=again.rid) == []


async def test_the_same_runs_start_cannot_spend_its_approval_twice(cf: Inv) -> None:
    # A batch names several runs; each digest still starts exactly one run, once.
    r = await claimed(cf)
    outcomes: list[object] = []

    async def twice(task: Task, lease: Lease) -> None:
        rec = record(r)
        for _ in range(2):
            outcomes.append(await lease.fenced_step(lambda scope: STEPS.start(task, scope, rec)))

    await drive(cf, r, twice)
    assert outcomes == [StepOutcome.STARTED, StepOutcome.APPROVAL_USED]
    assert len(await cf.sql("SELECT 1 FROM spa.agent_run WHERE run_id = :r", r=r.rid)) == 1


async def test_candidate_step_writes_pending_only_when_the_head_and_version_match(
    cf: Inv,
) -> None:
    r = await claimed(cf)
    outcomes: list[object] = []
    await drive(cf, r, start_then_candidate(r, outcomes))
    assert outcomes == [StepOutcome.STARTED, StepOutcome.DRAFTED]
    assert [tuple(d) for d in await _drafts(cf, r)] == [("PENDING", digest(f"candidate:{r.rid}"))]
    row = await _run_row(cf, r)
    assert (row.runner_outcome, row.model, row.prompt_tokens, row.settled_micro) == (
        "drafted", USAGE.model, USAGE.prompt_tokens, USAGE.settled_micro,
    )  # fmt: skip
    registered = await cf.sql(
        "SELECT kind FROM spa.evidence_registration WHERE run_id = :r", r=r.rid
    )
    assert [x.kind for x in registered] == ["case"]

    # A binding whose version is not the head's: case_changed, and no candidate.
    stale = await claimed(cf, r.row.case_id)
    seen: list[object] = []

    async def body(task: Task, lease: Lease) -> None:
        rec = record(stale, case_version=stale.head.version + 1)
        seen.append(await lease.fenced_step(lambda s: STEPS.start(task, s, rec)))
        draft = candidate(stale)
        seen.append(
            await lease.fenced_step(lambda s: STEPS.candidate(task, s, stale.rid, draft, USAGE))
        )

    await drive(cf, stale, body)
    assert seen == [StepOutcome.STARTED, StepOutcome.CASE_CHANGED]
    assert await _drafts(cf, stale) == []
    assert (await _run_row(cf, stale)).runner_outcome == "case_changed"


async def test_non_final_decision_before_candidate_or_replay_is_case_changed(cf: Inv) -> None:
    r = await claimed(cf)
    outcomes: list[object] = []

    async def query(task: Task, lease: Lease) -> None:
        await decide(cf.data, r.row.case_id, "BUDGET_HOLDER_QUERY")  # status unchanged

    await drive(cf, r, start_then_candidate(r, outcomes, between=query))
    assert outcomes == [StepOutcome.STARTED, StepOutcome.CASE_CHANGED]
    [case] = await cf.sql("SELECT status FROM spa.review_case WHERE id = :c", c=r.row.case_id)
    assert case.status == "REVIEW_REQUIRED"
    assert await _drafts(cf, r) == []
    row = await _run_row(cf, r)
    assert (row.runner_outcome, row.settled_micro) == ("case_changed", USAGE.settled_micro)


async def test_a_change_racing_the_step_waits_then_refuses(cf: Inv) -> None:
    r = await claimed(cf)
    outcomes: list[object] = []
    started, go = asyncio.Event(), asyncio.Event()

    async def hold(task: Task, lease: Lease) -> None:
        started.set()
        await go.wait()

    driving = asyncio.create_task(drive(cf, r, start_then_candidate(r, outcomes, between=hold)))
    await asyncio.wait_for(started.wait(), 30)
    async with connect(cf.cluster, "spa_app", database=DATABASE) as app:
        await app.begin()
        await decide_in(app, r.row.case_id, "BUDGET_HOLDER_QUERY")  # holds the case row
        go.set()
        for _ in range(200):  # the candidate step now waits on the decision's row lock
            waiting = await cf.sql(
                "SELECT count(*) AS n FROM pg_stat_activity WHERE usename = 'spa_worker' "
                "AND wait_event_type = 'Lock'"
            )
            if waiting[0].n:
                break
            await asyncio.sleep(0.05)
        else:
            pytest.fail("the candidate step never waited for the decision")
        await app.commit()
    await asyncio.wait_for(driving, 30)
    assert outcomes == [StepOutcome.STARTED, StepOutcome.CASE_CHANGED]
    assert await _drafts(cf, r) == []


async def test_permission_failure_is_counted_and_frees_the_slot(cf: Inv) -> None:
    r = await claimed(cf)
    event = await cf.selected(r.row.case_id)
    await cf.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=event.outbox_id)
    async with connect(cf.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.exec_driver_sql("REVOKE INSERT ON spa.agent_run FROM spa_worker")
    try:
        seen = await drive(cf, r, start(r, []), close=False)
    finally:
        async with connect(cf.cluster, "admin", database=DATABASE) as admin, admin.begin():
            await admin.exec_driver_sql("GRANT INSERT ON spa.agent_run TO spa_worker")
    assert seen.delivered == ["dead"]
    row = await cf.row(r.row.case_id)
    assert (row.state, row.reason_code, row.in_flight) == ("FAILED", "task_dead", False)
    assert await cf.sql("SELECT 1 FROM spa.agent_run") == []


# --- Publication and replay ------------------------------------------------------------

OCTOBER = date(2026, 10, 1)


@dataclass
class Drafting:
    """A runner running the real start and candidate steps; DRAFTED when the step drafts."""

    r: Running
    calls: int = 0
    draft: Candidate | None = None

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        self.calls += 1
        rec = record(self.r)
        started = await lease.fenced_step(lambda s: STEPS.start(task, s, rec))
        assert started is StepOutcome.STARTED
        draft = self.draft or candidate(self.r)
        done = await lease.fenced_step(lambda s: STEPS.candidate(task, s, rid, draft, USAGE))
        if done is StepOutcome.DRAFTED:
            return RunResult("DRAFTED", None)
        return RunResult("INCOMPLETE", done.value)


class _Refusing:
    """A runner that must never be called (replay)."""

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        raise AssertionError("replay called the runner")


async def _expire(cf: Inv, r: Running) -> None:
    event = await cf.selected(r.row.case_id)
    await cf.sql(
        "UPDATE spa.outbox SET lease_until = clock_timestamp() - interval '1 second' WHERE id = :i",
        i=event.outbox_id,
    )


async def _state(cf: Inv, r: Running) -> tuple[str, str | None, bool]:
    row = await cf.row(r.row.case_id)
    return row.state, row.reason_code, row.in_flight


async def drafted_unpublished(cf: Inv) -> Running:
    """A run whose ledger close recorded DRAFTED but whose publishing apply rolled back."""
    r = await claimed(cf)
    cf.runner = Drafting(r)
    failing = [True]

    def wrap(handler: Handler) -> Handler:
        if handler.event_type != RUN:
            return handler

        async def apply(task: Task, prepared: object, scope: Any) -> object:
            applied = await handler.apply(task, prepared, scope)
            if failing:
                failing.clear()
                raise RuntimeError("commit lost")  # an uncounted retry: everything rolls back
            return applied

        return replace(handler, apply=apply)

    cf.wrap = wrap
    try:
        assert await cf.deliver(await cf.selected(r.row.case_id)) == ["retry"]
    finally:
        cf.wrap = None
    assert await _state(cf, r) == ("RUNNING", None, True)
    assert [d.status for d in await _drafts(cf, r)] == ["PENDING"]
    await _expire(cf, r)
    cf.runner = _Refusing()  # replay never runs the agent again
    return r


async def _replay(cf: Inv, r: Running) -> list[str]:
    return await cf.deliver(await cf.selected(r.row.case_id))


async def _app_reads(cf: Inv, r: Running) -> list[Any]:
    async with as_role(cf, "spa_app", oid=ANALYST) as app:
        found = await app.execute(
            text("SELECT run_id, status FROM spa.case_file_draft WHERE run_id = :r"),
            {"r": r.rid},
        )
        return list(found)


async def _rebuilt(cf: Inv, october: list[list[str]]) -> None:
    quiet = line(910, "Quiet Supplier Ltd", "75.00", "10/10/2026")
    await published(cf.data, [quiet, *october], OCTOBER)
    await redetect(cf.data)
    assert (await builder(cf.data).run(TENANT_A)).outcome.value == "SEALED"


async def test_first_publication_under_the_real_login(cf: Inv) -> None:
    r = await claimed(cf)
    cf.runner = Drafting(r)
    event = await cf.selected(r.row.case_id)
    assert await cf.deliver(event) == ["done"]
    assert await _state(cf, r) == ("DRAFTED", None, False)
    assert [d.status for d in await _drafts(cf, r)] == ["PUBLISHED"]
    assert [tuple(x) for x in await _app_reads(cf, r)] == [(r.rid, "PUBLISHED")]
    [task] = await cf.sql("SELECT status FROM spa.outbox WHERE id = :i", i=event.outbox_id)
    assert task.status == "DONE"


async def test_replay_publication_under_the_real_login(cf: Inv) -> None:
    r = await drafted_unpublished(cf)
    assert await _replay(cf, r) == ["done"]
    assert await _state(cf, r) == ("DRAFTED", None, False)
    assert [d.status for d in await _drafts(cf, r)] == ["PUBLISHED"]
    assert len(await _app_reads(cf, r)) == 1


async def test_replay_never_calls_bind_run_or_opens_an_agent_session(cf: Inv) -> None:
    r = await drafted_unpublished(cf)  # its runner now raises if called
    assert await _replay(cf, r) == ["done"]  # published from the recorded run alone
    assert await _state(cf, r) == ("DRAFTED", None, False)


class _FailingFinish(_GuardedStore):
    """The worker store whose final ``finish`` fails once: the commit never happens."""

    fail: list[bool]

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        async with super().transaction() as tx:
            yield _FinishFails(tx, self.fail)


class _FinishFails:
    def __init__(self, tx: Any, fail: list[bool]) -> None:
        self._tx, self._fail = tx, fail

    def __getattr__(self, name: str) -> Any:
        attr = getattr(self._tx, name)
        if name != "finish":
            return attr

        async def finish(*args: Any, **kwargs: Any) -> Any:
            if self._fail:
                self._fail.clear()
                raise RuntimeError("outbox completion lost")
            return await attr(*args, **kwargs)

        return finish


async def test_apply_publish_finish_select_next_and_outbox_completion_are_atomic(cf: Inv) -> None:
    r = await claimed(cf)
    second = cf.cases_a[1].id
    assert (await cf.request(ANALYST, second)).status_code == 202  # waits for the slot
    cf.runner = Drafting(r)
    store = _FailingFinish(cf.data.worker)
    store.fail = [True]
    consumer = Consumer(store, cf.queue, KEY, cf.handlers(), GATE, NO_HEARTBEAT)
    event = await cf.selected(r.row.case_id)
    assert await consumer.handle(QueueMessage("m", "r", seal(event, KEY), 1)) == "retry"
    # Nothing of the apply survived: not the publication, the finish, nor the selection.
    assert await _state(cf, r) == ("RUNNING", None, True)
    assert [d.status for d in await _drafts(cf, r)] == ["PENDING"]
    assert not (await cf.row(second)).in_flight
    [task] = await cf.sql("SELECT status FROM spa.outbox WHERE id = :i", i=event.outbox_id)
    assert task.status == "PENDING"
    await _expire(cf, r)
    cf.runner = _Refusing()
    assert await _replay(cf, r) == ["done"]
    assert await _state(cf, r) == ("DRAFTED", None, False)
    assert [d.status for d in await _drafts(cf, r)] == ["PUBLISHED"]
    assert (await cf.row(second)).in_flight
    [task] = await cf.sql("SELECT status FROM spa.outbox WHERE id = :i", i=event.outbox_id)
    assert task.status == "DONE"


async def _changed_before_replay(cf: Inv, change: Callable[[Running], Awaitable[None]]) -> None:
    r = await drafted_unpublished(cf)
    await change(r)
    assert await _replay(cf, r) == ["done"]
    assert await _state(cf, r) == ("INCOMPLETE", "case_changed", False)
    assert [d.status for d in await _drafts(cf, r)] == ["PENDING"]  # private, never published
    assert await _app_reads(cf, r) == []
    assert (await _run_row(cf, r)).runner_outcome == "drafted"  # the recorded result stands


async def test_rebuild_with_unchanged_revision_before_replay_is_case_changed(cf: Inv) -> None:
    async def rebuild(r: Running) -> None:
        await _rebuilt(cf, [line(911, "Quiet Supplier Ltd", "80.00", "11/10/2026")])
        [head] = await cf.sql(
            "SELECT revision_no FROM spa.review_case WHERE id = :c", c=r.row.case_id
        )
        assert head.revision_no == r.head.revision_no

    await _changed_before_replay(cf, rebuild)


async def test_head_change_before_replay_is_case_changed(cf: Inv) -> None:
    async def move(r: Running) -> None:
        await _rebuilt(cf, [line(1, "Acme Widgets Ltd", "1250.00", "10/09/2026")])
        [head] = await cf.sql(
            "SELECT revision_no FROM spa.review_case WHERE id = :c", c=r.row.case_id
        )
        assert head.revision_no == r.head.revision_no + 1

    await _changed_before_replay(cf, move)


async def test_decision_before_replay_is_case_changed(cf: Inv) -> None:
    async def dismiss(r: Running) -> None:
        await decide(cf.data, r.row.case_id, "NOT_DUPLICATE")

    await _changed_before_replay(cf, dismiss)


async def test_replay_compares_the_persisted_original_version(cf: Inv) -> None:
    async def query(r: Running) -> None:
        await decide(cf.data, r.row.case_id, "BUDGET_HOLDER_QUERY")  # only the version moves

    await _changed_before_replay(cf, query)
    [case] = await cf.sql("SELECT version FROM spa.review_case WHERE id = :c", c=cf.cases_a[0].id)
    [bound] = await cf.sql("SELECT case_version FROM spa.agent_run")
    assert bound.case_version == case.version - 1  # never refreshed by the replay


async def test_revocation_before_replay_is_actor_revoked(cf: Inv) -> None:
    r = await drafted_unpublished(cf)
    await cf.sql("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o", o=ANALYST)
    assert await _replay(cf, r) == ["refused"]
    assert await _state(cf, r) == ("FAILED", "actor_revoked", False)
    assert [d.status for d in await _drafts(cf, r)] == ["PENDING"]


async def _started_then(cf: Inv, r: Running, then: Body) -> list[str]:
    async def body(task: Task, lease: Lease) -> None:
        rec = record(r)
        assert await lease.fenced_step(lambda s: STEPS.start(task, s, rec)) is StepOutcome.STARTED
        await then(task, lease)

    return (await drive(cf, r, body, close=False)).delivered


async def _unwritten(cf: Inv, r: Running) -> None:
    row = await _run_row(cf, r)
    assert (row.runner_outcome, row.outcome_code, row.model, row.prompt_tokens) == (
        None, None, None, None,
    )  # fmt: skip
    assert (row.settled_micro, row.generated_at) == (None, None)


async def test_terminal_paths_never_write_agent_run(cf: Inv) -> None:
    # The worker's DEAD path, after the start step.
    r = await claimed(cf)
    event = await cf.selected(r.row.case_id)
    await cf.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=event.outbox_id)

    async def fail(task: Task, lease: Lease) -> None:
        raise HandlerFailedError("deterministic")

    assert await _started_then(cf, r, fail) == ["dead"]
    assert await _state(cf, r) == ("FAILED", "task_dead", False)
    await _unwritten(cf, r)
    # The refusal path, after the start step of the next run.
    again = await claimed(cf, cf.cases_a[1].id)

    async def revoke(task: Task, lease: Lease) -> None:
        await cf.sql(
            "UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o", o=ANALYST
        )

    assert await _started_then(cf, again, revoke) == ["refused"]  # apply's own authorization
    assert await _state(cf, again) == ("FAILED", "actor_revoked", False)
    await _unwritten(cf, again)


async def test_admin_dead_with_a_started_run_frees_the_slot(cf: Inv) -> None:
    r = await claimed(cf)

    async def lost(task: Task, lease: Lease) -> None:
        raise RuntimeError("worker lost")  # uncounted: the run event stays live

    assert await _started_then(cf, r, lost) == ["retry"]
    assert (await _state(cf, r))[0] == "RUNNING"
    await _expire(cf, r)
    event = await cf.selected(r.row.case_id)
    await cf.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=event.outbox_id)
    response = await _admin_fail(cf, event)  # as spa_app, which has no agent_run grant
    assert response.status_code == 200 and response.json()["status"] == "DEAD", response.text
    assert await _state(cf, r) == ("FAILED", "task_dead", False)
    await _unwritten(cf, r)


async def test_run_ended_outside_the_runner_leaves_outcome_and_usage_null(cf: Inv) -> None:
    r = await claimed(cf)
    await drive(cf, r, start(r, []))  # started, then today's close: agent_not_available
    assert await _state(cf, r) == ("INCOMPLETE", "agent_not_available", False)
    await _unwritten(cf, r)


async def test_fake_mode_closes_agent_not_available(cf: Inv) -> None:
    # The worker's composition: no runner, so a started run spends nothing and drafts nothing.
    assert cf.runner is None
    r = await requested(cf)
    await cf.drain()
    assert await _state(cf, r) == ("INCOMPLETE", "agent_not_available", False)
    assert await cf.sql("SELECT run_id FROM spa.agent_run") == []
    assert await cf.sql("SELECT run_id FROM spa.case_file_draft") == []
    assert [k for k in cf.ledger.docs() if k.startswith("res:")] == []  # zero reservations
