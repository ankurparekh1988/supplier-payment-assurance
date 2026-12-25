"""Investigations end to end: real cases, the real API and worker, the offline ledger (AC7).

Cases come from the real pipeline on the ingestion test database. Requests go through
the API as people; events run through the real ``Consumer`` on the worker login, with a
memory queue standing in for the queue and the in-memory ledger for the spend ledger
(marked so any ledger call made inside a database transaction fails the test). No agent
exists yet, so a run that starts ends ``INCOMPLETE(agent_not_available)``.
"""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.api.app import create_app
from spa.app.cases import CaseService
from spa.app.dispatch import FastPath
from spa.app.identity import IdentityService, Pseudonyms
from spa.app.investigations import REQUESTED, RUN, AgentRunner, InvestigationService
from spa.app.ledger_store import LedgerUnavailableError
from spa.app.ops import RecoveryService
from spa.app.queue import QueueMessage, QueueUnavailableError
from spa.app.rate_limit import StepUpLimiter
from spa.app.spend_runs import Runs
from spa.app.tasks import Consumer, Handler, HandlerFailedError, Lease, Task, Timings
from spa.db.auth_store import PostgresAuthStore
from spa.db.investigations import investigation_handlers
from spa.db.outbox import PostgresDispatchStore, PostgresWorkerStore
from spa.domain.envelope import Envelope, seal
from spa.jobs import ledger_runs
from spa.testing.ledger_memory import DB_TRANSACTION_OPEN
from tests.integration.db.case_env import GATE, TWO_CASES, builder, cases, covered_world, line
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    open_env,
)
from tests.integration.db.people import (
    ADMIN,
    ANALYST,
    ANALYST_2,
    ANALYST_B,
    APPROVER,
    AUDITOR,
    CLERK,
    REVIEWER,
    seed_people,
)
from tests.integration.db.support import Cluster, connect, require_database, run, sqlstate
from tests.integration.db.test_auth_api import Person
from tests.tokens import DIRECTORY, OTHER_DIRECTORY, Issuer, verifier
from tests.unit.ledger.support import WORKER, World, opened

require_database()
pytestmark = pytest.mark.integration

KEY = b"k" * 32
THREE_CASES = [
    *TWO_CASES,
    line(7, "Gamma Tools Ltd", "640.00", "04/09/2026"),
    line(8, "Gamma Tools Ltd", "640.00", "07/09/2026"),
]
NO_HEARTBEAT = Timings(heartbeat=timedelta(minutes=10))


class MemoryQueue:
    """The queue port in memory: what was sent, in order; ``fail_sends`` loses sends."""

    def __init__(self) -> None:
        self.sent: list[str] = []
        self.fail_sends = False
        self.hidden: list[timedelta] = []

    async def send(self, body: str, ttl: timedelta) -> None:
        if self.fail_sends:
            raise QueueUnavailableError("send lost")
        self.sent.append(body)

    async def receive(self, limit: int, visibility: timedelta) -> list[QueueMessage]:
        taken, self.sent = self.sent[:limit], self.sent[limit:]
        return [QueueMessage(str(uuid4()), "r", body, 1) for body in taken]

    async def hide(self, message: QueueMessage, visibility: timedelta) -> QueueMessage:
        self.hidden.append(visibility)
        return message

    async def delete(self, message: QueueMessage) -> None:
        return None


@dataclass
class Inv:
    """The API, the worker and the offline ledger around the ingestion database."""

    client: httpx.AsyncClient
    provider: Issuer
    cluster: Cluster
    data: Env
    queue: MemoryQueue
    ledger: World
    cases_a: list[Any] = field(default_factory=list)
    cases_b: list[Any] = field(default_factory=list)
    ledger_down: bool = False
    no_ledger: bool = False
    open_fails: int = 0
    """Openings of the ledger that fail first, as a lost credential or object id would."""
    runs_wrap: Callable[[Runs], Runs] | None = None
    publish_fails: bool = False
    wrap: Callable[[Handler], Handler] | None = None
    runner: AgentRunner | None = None
    """The agent runner for STARTED runs; None keeps today's fake close."""
    admit: Callable[[Task], bool] | None = None
    """The consumer's acquisition check (the live execution bound); None admits all."""
    people: dict[UUID, Person] = field(default_factory=dict)

    async def sql(self, statement: str, **params: Any) -> list[Any]:
        return await self.data.sql(statement, **params)

    async def db_now(self) -> int:
        [row] = await self.sql("SELECT extract(epoch FROM clock_timestamp())::bigint AS n")
        return int(row.n)

    async def person(self, oid: UUID, tenant: UUID = TENANT_A) -> Person:
        if oid not in self.people:
            who = Person(self, oid, f"sid-{uuid4()}")  # type: ignore[arg-type]
            await who.sign_in(tenant)
            self.people[oid] = who
        return self.people[oid]

    async def request(
        self, oid: UUID, case_id: UUID, tenant: UUID = TENANT_A, key: UUID | None = None
    ) -> httpx.Response:
        who = await self.person(oid, tenant)
        return await self.client.post(
            f"/api/v1/cases/{case_id}/investigation",
            headers={**who.headers(tenant), "Idempotency-Key": str(key or uuid4())},
        )

    async def read(self, oid: UUID, case_id: UUID, tenant: UUID = TENANT_A) -> httpx.Response:
        who = await self.person(oid, tenant)
        return await self.client.get(
            f"/api/v1/cases/{case_id}/investigation", headers=who.headers(tenant)
        )

    @asynccontextmanager
    async def _opened(self) -> AsyncIterator[tuple[Any, Any, str]]:
        if self.ledger_down:
            raise LedgerUnavailableError
        if self.open_fails:
            self.open_fails -= 1
            raise RuntimeError("no object id in the token")
        yield self.ledger.store, self.ledger.snaps, WORKER

    @asynccontextmanager
    async def _runs(self) -> AsyncIterator[Runs]:
        # The worker's own opener, over the memory ledger: opening failures translate there.
        open_runs = ledger_runs(self._opened, clock=self.ledger.clock)
        assert open_runs is not None
        async with open_runs() as runs:
            yield self.runs_wrap(runs) if self.runs_wrap else runs

    async def _publish(self, envelope: Envelope) -> object:
        if self.publish_fails:
            raise QueueUnavailableError("lost")
        return await FastPath(self.queue, KEY).publish(envelope)

    def handlers(self) -> dict[str, Handler]:
        runs = None if self.no_ledger else self._runs
        built = investigation_handlers(
            _GuardedStore(self.data.worker), runs, self._publish, runner=self.runner
        )
        return {k: self.wrap(h) if self.wrap else h for k, h in built.items()}

    def consumer(self) -> Consumer:
        store = _GuardedStore(self.data.worker)
        return Consumer(
            store, self.queue, KEY, self.handlers(), GATE, NO_HEARTBEAT, admit=self.admit
        )

    async def deliver(self, envelope: Envelope | None = None) -> list[str]:
        """Handle one delivery: the given event, or everything currently queued."""
        consumer = self.consumer()
        if envelope is not None:
            message = QueueMessage(str(uuid4()), "r", seal(envelope, KEY), 1)
            return [await consumer.handle(message)]
        return [await consumer.handle(m) for m in await self.queue.receive(32, timedelta(0))]

    async def drain(self) -> None:
        for _ in range(10):
            if not self.queue.sent:
                return
            await self.deliver()

    async def row(self, case_id: UUID) -> Any:
        [row] = await self.sql("SELECT * FROM spa.investigation WHERE case_id = :c", c=case_id)
        return row

    async def tasks(self, case_id: UUID) -> list[Any]:
        return await self.sql(
            "SELECT o.* FROM spa.outbox o JOIN spa.investigation i ON i.id = o.subject_id "
            "WHERE i.case_id = :c ORDER BY o.created_at, o.id",
            c=case_id,
        )

    async def selected(self, case_id: UUID) -> Envelope:
        row = await self.row(case_id)
        [task] = await self.sql(
            "SELECT * FROM spa.outbox WHERE id = :id", id=row.selected_outbox_id
        )
        return Envelope(
            task.id, task.tenant_id, task.event_type, task.dedup_key, task.created_at,
            task.replay_count,
        )  # fmt: skip


class _GuardedStore(PostgresWorkerStore):
    """The worker store, marking every transaction so a ledger call inside one fails."""

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[Any]:
        token = DB_TRANSACTION_OPEN.set(True)
        try:
            async with super().transaction() as tx:
                yield tx
        finally:
            DB_TRANSACTION_OPEN.reset(token)


class _Probe:
    async def check(self) -> None:
        return None


@dataclass(frozen=True)
class Built:
    """The module's cases, built once through the real pipeline (A: three, B: two)."""

    a: list[Any]
    b: list[Any]


async def _build(env: Env, lines: list[list[str]], tenant: UUID) -> list[Any]:
    await covered_world(env, lines, tenant)
    result = await builder(env).run(tenant)
    assert result.outcome.value == "SEALED", result
    found = await env.sql("SELECT id FROM spa.review_case WHERE tenant_id = :t", t=tenant)
    mine = {r.id for r in found}
    return [c for c in await cases(env) if c.status == "REVIEW_REQUIRED" and c.id in mine]


@pytest.fixture(scope="module")
def built(cluster: Cluster, ingest_db: str) -> Built:  # noqa: F811
    async def build() -> Built:
        async with open_env(cluster) as env:
            await seed_people(cluster)
            a = await _build(env, THREE_CASES, TENANT_A)
            return Built(a, await _build(env, TWO_CASES, TENANT_B))

    built_: Built = run(build())
    return built_


async def _reset(cluster: Cluster) -> None:
    """Each test starts with no investigation or task and nobody revoked; cases stay."""
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.exec_driver_sql("SET LOCAL session_replication_role = replica")
        await admin.exec_driver_sql(
            "TRUNCATE spa.case_file_draft, spa.evidence_registration, spa.agent_run, "
            "spa.investigation_request, spa.investigation, spa.processed_event, "
            "spa.poison_obligation, spa.outbox"
        )
        await admin.exec_driver_sql("UPDATE spa.membership SET revoked_at = NULL")


@pytest.fixture
async def inv(cluster: Cluster, built: Built) -> AsyncIterator[Inv]:
    await _reset(cluster)
    worker = create_async_engine(cluster.url("spa_worker", DATABASE), poolclass=NullPool)
    env = Env(cluster, worker)
    provider = Issuer()
    provider.add_key(DIRECTORY)
    provider.add_key(OTHER_DIRECTORY)
    queue = MemoryQueue()
    world = await opened()
    holder: list[Inv] = []

    @asynccontextmanager
    async def probe() -> AsyncIterator[_Probe]:
        yield _Probe()

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        engine = create_async_engine(env.cluster.url("spa_app", DATABASE), poolclass=NullPool)
        try:
            yield IdentityService(
                verifier(provider, DIRECTORY, OTHER_DIRECTORY),
                PostgresAuthStore(engine),
                Pseudonyms(b"k" * 40),
                StepUpLimiter(burst=1_000, global_burst=1_000),
            )
        finally:
            await engine.dispose()

    @asynccontextmanager
    async def investigations(service: IdentityService) -> AsyncIterator[InvestigationService]:
        yield InvestigationService(service, GATE, lambda e: holder[0]._publish(e))

    @asynccontextmanager
    async def recovery(service: IdentityService) -> AsyncIterator[RecoveryService]:
        yield RecoveryService(service, GATE, handlers=investigation_handlers())

    app = create_app(
        probe,
        readiness_timeout_seconds=1,
        identity_provider=identity,
        case_provider=lambda service: CaseService(service, GATE),
        investigation_provider=investigations,
        recovery_provider=recovery,
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            holder.append(Inv(client, provider, cluster, env, queue, world, built.a, built.b))
            try:
                yield holder[0]
            finally:
                await worker.dispose()


async def _world(inv: Inv, lines: object = None, tenant: UUID = TENANT_A) -> list[Any]:
    """The module's REVIEW_REQUIRED cases in ``tenant`` (built once, before any test)."""
    return inv.cases_a if tenant == TENANT_A else inv.cases_b


async def _state(inv: Inv, case_id: UUID) -> tuple[str, int, str | None, bool]:
    row = await inv.row(case_id)
    return row.state, row.run_no, row.reason_code, row.in_flight


async def _revoke(inv: Inv, oid: UUID) -> None:
    await inv.sql("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o", o=oid)


def _ledger_month(inv: Inv) -> dict[str, Any]:
    return dict(inv.ledger.docs()["month:2026-12"])


def _failing_prepare(handler: Handler) -> Handler:
    async def prepare(task: Task, lease: Lease) -> object:
        raise HandlerFailedError("deterministic")

    return replace(handler, prepare=prepare)


# --- Requests and reads ---------------------------------------------------------------


async def test_analyst_and_compliance_reviewer_may_request_and_others_may_not(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    accepted = await inv.request(ANALYST, first.id)
    assert accepted.status_code == 202, accepted.text
    assert (accepted.json()["state"], accepted.json()["run_no"]) == ("QUEUED", 1)
    assert (await inv.request(REVIEWER, second.id)).status_code == 202  # D4
    for oid in (CLERK, APPROVER, ADMIN, AUDITOR):
        refused = await inv.request(oid, first.id)
        assert refused.status_code == 403, (oid, refused.text)


async def test_an_idempotent_request_replays_and_another_is_409_while_active(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    key = uuid4()
    assert (await inv.request(ANALYST, first.id, key=key)).json()["replayed"] is False
    again = await inv.request(ANALYST, first.id, key=key)
    assert again.status_code == 202 and again.json()["replayed"] is True
    assert len(await inv.tasks(first.id)) == 1  # one event, however often retried
    other = await inv.request(ANALYST_2, first.id)
    assert (other.status_code, other.json()["code"]) == (409, "conflict_version")
    reused = await inv.request(ANALYST, second.id, key=key)
    assert (reused.status_code, reused.json()["code"]) == (409, "idempotency_conflict")


async def test_get_keeps_visibility_and_engagement(inv: Inv) -> None:
    first, *_ = await _world(inv)
    never = await inv.read(ANALYST, first.id)
    assert (never.status_code, never.json()["state"]) == (200, "NOT_REQUESTED")
    assert (await inv.read(AUDITOR, first.id)).status_code == 403  # no case access yet
    assert (await inv.read(CLERK, first.id)).status_code == 403  # no case.read
    assert (await inv.read(ANALYST_B, first.id, TENANT_B)).status_code == 404
    assert (await inv.read(ANALYST, uuid4())).status_code == 404


async def test_two_tenant_isolation(inv: Inv) -> None:
    [case_a, *_] = await _world(inv)
    [case_b, *_] = await _world(inv, TWO_CASES, TENANT_B)
    assert (await inv.request(ANALYST_B, case_a.id, TENANT_B)).status_code == 404
    assert (await inv.request(ANALYST, case_b.id)).status_code == 404
    assert (await inv.request(ANALYST, case_a.id)).status_code == 202
    assert (await inv.request(ANALYST_B, case_b.id, TENANT_B)).status_code == 202
    # One slot per tenant: each tenant has its own in flight.
    flying = await inv.sql("SELECT tenant_id FROM spa.investigation WHERE in_flight")
    assert sorted(r.tenant_id for r in flying) == sorted([TENANT_A, TENANT_B])


# --- Selection ----------------------------------------------------------------------


async def test_concurrent_selection_one_in_flight(inv: Inv) -> None:
    cases_ = await _world(inv)
    results = await asyncio.gather(*(inv.request(ANALYST, c.id) for c in cases_))
    assert [r.status_code for r in results] == [202] * len(cases_)
    flying = await inv.sql("SELECT id FROM spa.investigation WHERE in_flight")
    assert len(flying) == 1
    events = await inv.sql(
        "SELECT o.id FROM spa.outbox o JOIN spa.investigation i ON i.id = o.subject_id"
    )
    assert len(events) == 1  # only the selected one has an event
    assert len(inv.queue.sent) == 1


@pytest.mark.parametrize("rule", ["tie_break", "severity"])
async def test_priority_tie_break_stable(inv: Inv, rule: str) -> None:
    first, second, third = await _world(inv)
    for case in (first, second, third):
        assert (await inv.request(ANALYST, case.id)).status_code == 202  # the first is selected
    # Equal on every priority key: the id decides, whatever the request order.
    await inv.sql(
        "UPDATE spa.investigation SET severity_rank = 1, exposure = 10, "
        "requested_at = '2026-12-18T12:00:00Z' WHERE case_id IN (:a, :b)",
        a=second.id, b=third.id,
    )  # fmt: skip
    ordered = await inv.sql(
        "SELECT case_id FROM spa.investigation WHERE case_id IN (:a, :b) ORDER BY id",
        a=second.id, b=third.id,
    )  # fmt: skip
    expected = ordered[0].case_id
    if rule == "severity":  # a higher severity beats the id (and any older request)
        expected = ordered[1].case_id
        await inv.sql(
            "UPDATE spa.investigation SET severity_rank = 0 WHERE case_id = :c", c=expected
        )
    for _ in range(2):  # the first runs to its outcome and frees the slot
        await inv.deliver(await inv.selected(first.id))
    assert (await inv.row(first.id)).state == "INCOMPLETE"
    assert [r.case_id for r in await inv.sql(
        "SELECT case_id FROM spa.investigation WHERE in_flight")] == [expected]  # fmt: skip


# --- Handoff, outcomes and the slot -----------------------------------------------------


async def test_handoff_moves_selected_outbox_id(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    requested = await inv.selected(first.id)
    assert requested.event_type == REQUESTED
    assert await inv.deliver() == ["done"]
    row = await inv.row(first.id)
    run = await inv.selected(first.id)
    assert (row.state, run.event_type, run.outbox_id != requested.outbox_id) == (
        "RUNNING", RUN, True,
    )  # fmt: skip
    assert len(inv.queue.sent) == 1  # after_commit published exactly the run event


async def test_no_runner_incomplete_encumbrance_returned(inv: Inv) -> None:
    first, *_ = await _world(inv)
    before = _ledger_month(inv)["alloc"]["dev"]
    await inv.request(ANALYST, first.id)
    await inv.drain()
    assert await _state(inv, first.id) == ("INCOMPLETE", 1, "agent_not_available", False)
    month = _ledger_month(inv)
    dev = month["alloc"]["dev"]
    assert (dev["settled"], dev["unknown"]) == (before["settled"], before["unknown"])  # nothing
    assert month["day_agent_runs"] == 1  # one claimed run, closed with its budget returned
    runs = [d for k, d in inv.ledger.docs().items() if k.startswith("devrun:")]
    assert [(r["state"], r["outcome"], r["settled"], r["open"]) for r in runs] == [
        ("CLOSED", "INCOMPLETE", 0, 0)
    ]
    body = (await inv.read(ANALYST, first.id)).json()
    assert (body["state"], body["reason_code"]) == ("INCOMPLETE", "agent_not_available")
    [case] = await inv.sql("SELECT status FROM spa.review_case WHERE id = :c", c=first.id)
    assert case.status == "REVIEW_REQUIRED"  # never reported as investigated


@pytest.mark.parametrize(
    "outcome",
    ["incomplete", "deferred_disabled", "deferred_budget", "refused", "ledger_unavailable"],
)
async def test_every_terminal_outcome_frees_slot_and_selects_next(inv: Inv, outcome: str) -> None:
    first, second, _ = await _world(inv)
    requester = ANALYST_2 if outcome == "refused" else ANALYST
    await inv.request(requester, first.id)
    await inv.request(ANALYST, second.id)
    if outcome == "deferred_disabled":
        await inv.ledger.owner().disable()
    elif outcome == "deferred_budget":
        inv.ledger.store.tamper("month:2026-12", day_agent_max=0)
    elif outcome == "refused":
        await _revoke(inv, ANALYST_2)
    elif outcome == "ledger_unavailable":
        inv.ledger_down = True
    for _ in range(MAX_ATTEMPTS):  # deliver the first's own events until it ends
        if not (await inv.row(first.id)).in_flight:
            break
        await inv.deliver(await inv.selected(first.id))
    expected = {
        "incomplete": ("INCOMPLETE", "agent_not_available"),
        "deferred_disabled": ("DEFERRED_DISABLED", "disabled"),
        "deferred_budget": ("DEFERRED_BUDGET", "budget"),
        "refused": ("FAILED", "actor_revoked"),
        "ledger_unavailable": ("FAILED", "ledger_unavailable"),
    }[outcome]
    state, _, reason, in_flight = await _state(inv, first.id)
    assert ((state, reason), in_flight) == (expected, False)
    nxt = await inv.row(second.id)
    assert (nxt.in_flight, nxt.state) == (True, "QUEUED")
    requested = [t for t in await inv.tasks(second.id) if t.event_type == REQUESTED]
    assert len(requested) == 1  # selected exactly once


MAX_ATTEMPTS = 3  # the first claim and its two retries


async def test_retries_two_then_failed_ledger_unavailable(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    inv.ledger_down = True
    attempts = []
    for _ in range(MAX_ATTEMPTS):
        assert await inv.deliver(await inv.selected(first.id)) == ["done"]
        row = await inv.row(first.id)
        attempts.append((row.state, row.attempt))
    assert attempts == [("QUEUED", 1), ("QUEUED", 2), ("FAILED", 2)]
    assert (await inv.row(first.id)).reason_code == "ledger_unavailable"
    assert len([t for t in await inv.tasks(first.id) if t.event_type == REQUESTED]) == 3


async def test_retry_row_not_published_before_eleven_minutes(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    inv.queue.sent.clear()
    inv.ledger_down = True
    await inv.deliver(await inv.selected(first.id))
    retry = await inv.selected(first.id)
    assert inv.queue.sent == []  # no fast path for a retry
    assert retry.outbox_id not in await _sweepable(inv)
    await inv.sql(
        "UPDATE spa.outbox SET created_at = created_at - interval '12 minutes' WHERE id = :id",
        id=retry.outbox_id,
    )
    assert retry.outbox_id in await _sweepable(inv)


async def _sweepable(inv: Inv) -> set[UUID]:
    engine = create_async_engine(inv.cluster.url("spa_dispatcher", DATABASE), poolclass=NullPool)
    try:
        async with PostgresDispatchStore(engine).transaction() as tx:
            return {c.envelope.outbox_id for c in await tx.candidates(None, 1000)}
    finally:
        await engine.dispose()


async def test_lost_after_commit_recovered_by_sweep(inv: Inv) -> None:
    first, *_ = await _world(inv)
    inv.publish_fails = True
    assert (await inv.request(ANALYST, first.id)).status_code == 202  # still accepted
    requested = await inv.selected(first.id)
    assert await inv.deliver(requested) == ["done"]  # the worker's publication is lost too
    run = await inv.selected(first.id)
    assert inv.queue.sent == [] and (await inv.row(first.id)).state == "RUNNING"
    await inv.sql(
        "UPDATE spa.outbox SET created_at = created_at - interval '12 minutes' WHERE id = :id",
        id=run.outbox_id,
    )
    assert run.outbox_id in await _sweepable(inv)  # the sweep sends it


async def test_after_commit_failure_keeps_outcome(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    inv.publish_fails = True
    assert await inv.deliver(await inv.selected(first.id)) == ["done"]
    assert (await inv.row(first.id)).state == "RUNNING"


@pytest.mark.parametrize("stage", ["queued", "running"])
async def test_actor_revoked_from_queued_and_running(inv: Inv, stage: str) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST_2, first.id)
    await inv.request(ANALYST, second.id)
    if stage == "running":
        await inv.deliver(await inv.selected(first.id))
        assert (await inv.row(first.id)).state == "RUNNING"
    await _revoke(inv, ANALYST_2)
    assert await inv.deliver(await inv.selected(first.id)) == ["refused"]
    assert await _state(inv, first.id) == ("FAILED", 1, "actor_revoked", False)
    assert (await inv.row(second.id)).in_flight  # the next one is selected


# --- Stale events and DEAD ---------------------------------------------------------------


async def test_stale_first_event_replay_leaves_live_run(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    requested = await inv.selected(first.id)
    await inv.deliver(requested)
    run = await inv.selected(first.id)
    assert await inv.deliver(requested) == ["duplicate"]  # the DONE row is never rerun
    # Even run directly against the live row, the first event no longer owns it.
    handler = inv.handlers()[REQUESTED]
    await _apply_directly(inv, handler, requested, prepared=None)
    assert (await inv.row(first.id)).state == "RUNNING"
    assert (await inv.selected(first.id)).outbox_id == run.outbox_id


async def _apply_directly(inv: Inv, handler: Handler, event: Envelope, prepared: object) -> None:
    [row] = await inv.sql("SELECT subject_id FROM spa.outbox WHERE id = :id", id=event.outbox_id)
    task = Task(event, row.subject_id, None)  # type: ignore[arg-type]
    async with PostgresWorkerStore(inv.data.worker).transaction() as tx:
        await tx.use_service_context(event.tenant_id)
        assert handler.lock_rows is not None and handler.on_refused is not None
        await handler.lock_rows(task, tx)
        await handler.apply(task, prepared, tx)
        await handler.on_refused(task, "actor_revoked", tx)
        if handler.on_terminal is not None:
            await handler.on_terminal(task, tx)


async def test_stale_refusal_or_replay_leaves_newer_run(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.drain()  # run 1 ends INCOMPLETE
    old_requested, old_run = [Envelope(t.id, t.tenant_id, t.event_type, t.dedup_key,
                                       t.created_at, t.replay_count)
                              for t in await inv.tasks(first.id)]  # fmt: skip
    assert (await inv.request(ANALYST, first.id)).json()["run_no"] == 2
    newer = await inv.row(first.id)
    for handler, event in ((inv.handlers()[REQUESTED], old_requested),
                           (inv.handlers()[RUN], old_run)):  # fmt: skip
        await _apply_directly(inv, handler, event, prepared=None)
    after = await inv.row(first.id)
    assert (after.state, after.run_no, after.selected_outbox_id, after.version) == (
        newer.state, newer.run_no, newer.selected_outbox_id, newer.version,
    )  # fmt: skip


@pytest.mark.parametrize("path", ["failure_limit", "crash_gap"])
async def test_dead_worker_path_terminalizes_matching_and_selects_next(inv: Inv, path: str) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    event = await inv.selected(first.id)
    if path == "failure_limit":
        await inv.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=event.outbox_id)
        inv.wrap = _failing_prepare
    else:
        await inv.sql("UPDATE spa.outbox SET failure_count = 5 WHERE id = :id", id=event.outbox_id)
    assert await inv.deliver(event) == ["dead"]
    assert await _state(inv, first.id) == ("FAILED", 1, "task_dead", False)
    nxt = await inv.row(second.id)
    assert nxt.in_flight and nxt.state == "QUEUED"


async def test_nonterminal_admin_or_counted_failure_keeps_selected_run(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    event = await inv.selected(first.id)
    inv.wrap = _failing_prepare
    assert await inv.deliver(event) == ["failed"]  # counted, below the limit
    response = await _admin_fail(inv, event)
    assert response.status_code == 200 and response.json()["status"] == "PENDING"
    row = await inv.row(first.id)
    assert (row.state, row.in_flight, row.selected_outbox_id) == ("QUEUED", True, event.outbox_id)
    assert not (await inv.row(second.id)).in_flight


async def _admin_fail(inv: Inv, event: Envelope) -> httpx.Response:
    [row] = await inv.sql(
        "SELECT replay_count, failure_count, lease_gen FROM spa.outbox WHERE id = :id",
        id=event.outbox_id,
    )
    admin = await inv.person(ADMIN)
    return await inv.client.post(
        f"/api/v1/outbox/{event.outbox_id}/fail",
        headers=admin.headers(TENANT_A),
        json={
            "expected_replay_count": row.replay_count,
            "expected_failure_count": row.failure_count,
            "expected_lease_gen": row.lease_gen,
            "reason": "stuck_task",
        },
    )


async def test_admin_fail_terminalizes_matching_and_selects_next(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.deliver(await inv.selected(first.id))  # RUNNING: the run event owns it
    await inv.request(ANALYST, second.id)
    run = await inv.selected(first.id)
    await inv.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=run.outbox_id)
    response = await _admin_fail(inv, run)
    assert response.status_code == 200 and response.json()["status"] == "DEAD", response.text
    assert await _state(inv, first.id) == ("FAILED", 1, "task_dead", False)
    assert (await inv.row(second.id)).in_flight
    # The run's ledger liability is left to the reconciler, never released here.
    runs = [d for k, d in inv.ledger.docs().items() if k.startswith("devrun:")]
    assert [r["state"] for r in runs] == ["CLAIMED"]


async def test_terminal_failure_selects_next_once(inv: Inv) -> None:
    first, second, third = await _world(inv)
    for case in (first, second, third):
        await inv.request(ANALYST, case.id)
    event = await inv.selected(first.id)
    await inv.sql("UPDATE spa.outbox SET failure_count = 5 WHERE id = :id", id=event.outbox_id)
    assert await inv.deliver(event) == ["dead"]
    assert await inv.deliver(event) == ["duplicate"]  # redelivered: terminal, nothing more
    flying = await inv.sql("SELECT case_id FROM spa.investigation WHERE in_flight")
    assert len(flying) == 1
    requested = await inv.sql(
        "SELECT o.id FROM spa.outbox o JOIN spa.investigation i ON i.id = o.subject_id "
        "WHERE i.case_id <> :c",
        c=first.id,
    )
    assert len(requested) == 1  # exactly one next selection


async def test_terminal_paths_leave_other_tenant_unchanged(inv: Inv) -> None:
    first, *_ = await _world(inv)
    [case_b, *_] = await _world(inv, TWO_CASES, TENANT_B)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST_B, case_b.id, TENANT_B)
    before = await inv.row(case_b.id)
    event = await inv.selected(first.id)
    await inv.sql("UPDATE spa.outbox SET failure_count = 5 WHERE id = :id", id=event.outbox_id)
    assert await inv.deliver(event) == ["dead"]
    after = await inv.row(case_b.id)
    assert (after.state, after.in_flight, after.selected_outbox_id, after.version) == (
        before.state, before.in_flight, before.selected_outbox_id, before.version,
    )  # fmt: skip


async def test_no_remote_call_inside_apply_or_on_refused(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST_2, second.id)
    # Every worker transaction is marked: a ledger call inside one raises and is retried,
    # so these complete only because every ledger call happens in prepare.
    for _ in range(2):
        assert await inv.deliver(await inv.selected(first.id)) == ["done"]
    assert (await inv.row(first.id)).state == "INCOMPLETE"
    await _revoke(inv, ANALYST_2)
    assert await inv.deliver(await inv.selected(second.id)) == ["refused"]
    assert (await inv.row(second.id)).state == "FAILED"


async def test_a_ledger_call_inside_a_transaction_is_caught(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)

    def inside(handler: Handler) -> Handler:
        async def apply(task: Task, prepared: object, scope: Any) -> object:
            async with inv._runs() as runs:
                await runs.reconcile()  # a ledger call inside the final transaction
            return await handler.apply(task, prepared, scope)

        return replace(handler, apply=apply)

    inv.wrap = inside
    assert await inv.deliver(await inv.selected(first.id)) == ["retry"]  # caught, not counted
    assert (await inv.row(first.id)).state == "QUEUED"


async def test_a_run_whose_ledger_settings_vanished_fails_visibly(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    await inv.deliver(await inv.selected(first.id))  # claimed: RUNNING
    inv.no_ledger = True
    assert await inv.deliver(await inv.selected(first.id)) == ["done"]
    assert await _state(inv, first.id) == ("FAILED", 1, "ledger_unavailable", False)
    assert (await inv.row(second.id)).in_flight  # the slot moves on


async def test_only_standard_investigations_exist_until_screening(inv: Inv) -> None:
    first, *_ = await _world(inv)
    with pytest.raises(Exception) as refused:  # judged by its SQLSTATE below
        await inv.sql(
            "INSERT INTO spa.investigation (tenant_id, id, case_id, state, run_no, attempt, "
            "severity_rank, exposure, requester_directory, requester_oid, "
            "requested_by_pseudonym, restricted_class) VALUES (:t, :i, :c, 'QUEUED', 1, 0, "
            "0, 1, :i, :i, 'p', 'SCREENING')",
            t=TENANT_A, i=uuid4(), c=first.id,
        )  # fmt: skip
    assert sqlstate(refused.value) == "23514"  # the STANDARD-only check


# --- R170: claim recovery, durable keys, ledger outages, outcomes, selection failures ---


async def _devruns(inv: Inv) -> list[dict[str, Any]]:
    return [dict(d) for k, d in inv.ledger.docs().items() if k.startswith("devrun:")]


async def test_a_run_under_claim_recovery_is_finished_once_and_the_next_selected(
    inv: Inv,
) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    await inv.deliver(await inv.selected(first.id))  # claimed, bound to the first event
    before = _ledger_month(inv)["alloc"]["dev"]
    inv.ledger.clock.advance(minutes=16)  # the run event is delayed past the claim deadline
    runs = Runs(inv.ledger.ledger())
    [run] = await _devruns(inv)
    found = (await inv.ledger.store.get([f"devrun:{run['id']}"]))[f"devrun:{run['id']}"]
    assert await runs._begin_close(found, "FAILED", "claim_expired")  # reconciler paused here
    assert (await _devruns(inv))[0]["state"] == "CLOSING"
    held = inv.ledger.docs()
    event = await inv.selected(first.id)
    assert await inv.deliver(event) == ["failed"]  # refused: counted, the ledger untouched
    assert inv.ledger.docs() == held
    assert (await inv.row(first.id)).in_flight and (await inv.row(second.id)).in_flight is False
    await runs.reconcile()  # the paused reconciler resumes and transfers, once
    [closed] = await _devruns(inv)
    assert (closed["state"], closed["outcome"], closed["reason"]) == (
        "CLOSED", "FAILED", "claim_expired",
    )  # fmt: skip
    assert await inv.deliver(event) == ["done"]  # the same event now replays CLOSED
    assert await _state(inv, first.id) == ("FAILED", 1, "run_interrupted", False)
    assert (await inv.row(second.id)).in_flight  # one next selection
    after = _ledger_month(inv)["alloc"]["dev"]
    assert before["encumbered"] > 0  # the claim held the run's budget
    assert after == before | {"encumbered": 0}  # returned once; settled and unknown unmoved
    requested = [t for t in await inv.tasks(second.id) if t.event_type == REQUESTED]
    assert len(requested) == 1


@pytest.mark.parametrize("mismatch", ["tenant", "tenant_closing", "binding", "lease_ahead"])
async def test_a_refused_takeover_never_touches_the_ledger_and_ends_bounded(
    inv: Inv, mismatch: str
) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    await inv.deliver(await inv.selected(first.id))  # claimed; RUNNING in the database
    event = await inv.selected(first.id)
    [run] = await _devruns(inv)
    key = f"devrun:{run['id']}"
    # Deliberately inconsistent ledger rows: refusals the handler can't verify.
    if mismatch.startswith("tenant"):
        inv.ledger.clock.advance(minutes=16)
        extra = {"state": "CLOSING"} if mismatch == "tenant_closing" else {}
        inv.ledger.store.tamper(key, tenant=str(TENANT_B), **extra)
    elif mismatch == "binding":
        inv.ledger.clock.advance(minutes=16)
        inv.ledger.store.tamper(key, state="CLOSING", outbox_id=str(uuid4()))
    else:  # a newer lease in the ledger than the database granted this delivery
        inv.ledger.store.tamper(key, state="RUNNING", outbox_id=str(event.outbox_id), lease_gen=99)
    held = inv.ledger.docs()
    assert await inv.deliver(event) == ["failed"]  # never STALE, never recovered by id
    assert inv.ledger.docs() == held  # no handler change to the rejected run or counters
    task = await inv.row(first.id)
    [owner] = await inv.sql("SELECT status FROM spa.outbox WHERE id = :id", id=event.outbox_id)
    assert (task.state, task.in_flight, owner.status) == ("RUNNING", True, "PENDING")
    await inv.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=event.outbox_id)
    assert await inv.deliver(event) == ["dead"]  # bounded: the existing DEAD path
    assert await _state(inv, first.id) == ("FAILED", 1, "task_dead", False)
    assert (await inv.row(second.id)).in_flight
    assert inv.ledger.docs() == held


async def test_a_late_retry_of_a_key_replays_and_never_starts_a_run(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    key_a = uuid4()
    assert (await inv.request(ANALYST, first.id, key=key_a)).json()["replayed"] is False
    await inv.drain()  # run 1 ends
    assert (await inv.request(ANALYST_2, first.id)).json()["run_no"] == 2  # B, someone else
    await inv.drain()  # run 2 ends
    debits = _ledger_month(inv)["day_agent_runs"]
    events = len(await inv.tasks(first.id))
    retries = await asyncio.gather(*(inv.request(ANALYST, first.id, key=key_a) for _ in range(3)))
    assert [(r.status_code, r.json()["replayed"]) for r in retries] == [(202, True)] * 3
    row = await inv.row(first.id)
    assert (row.run_no, row.state, row.in_flight) == (2, "INCOMPLETE", False)
    assert (_ledger_month(inv)["day_agent_runs"], len(await inv.tasks(first.id))) == (
        debits, events,
    )  # no new run, event or daily debit  # fmt: skip
    reused = await inv.request(ANALYST, second.id, key=key_a)
    assert (reused.status_code, reused.json()["code"]) == (409, "idempotency_conflict")
    assert (await inv.request(ANALYST_2, first.id, key=key_a)).json()["run_no"] == 3  # not theirs


async def test_a_retry_rechecks_permission_and_visibility(inv: Inv) -> None:
    first, *_ = await _world(inv)
    key = uuid4()
    await inv.request(ANALYST_2, first.id, key=key)
    await inv.sql("UPDATE spa.membership SET role = 'ap_clerk' WHERE subject_oid = :o", o=ANALYST_2)
    try:
        assert (await inv.request(ANALYST_2, first.id, key=key)).status_code == 403
    finally:
        await inv.sql(
            "UPDATE spa.membership SET role = 'assurance_analyst' WHERE subject_oid = :o",
            o=ANALYST_2,
        )


async def test_first_event_opening_failures_retry_twice_then_fail(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    inv.open_fails = 99  # the credential's object id can't be had
    for _ in range(MAX_ATTEMPTS):
        assert await inv.deliver(await inv.selected(first.id)) == ["done"]
    assert await _state(inv, first.id) == ("FAILED", 1, "ledger_unavailable", False)
    assert (await inv.row(second.id)).in_flight and await _devruns(inv) == []


async def test_first_event_recovers_after_an_opening_failure_with_one_claim(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    inv.open_fails = 1
    await inv.deliver(await inv.selected(first.id))  # attempt 0: retry row
    await inv.deliver(await inv.selected(first.id))  # attempt 1: claimed
    assert (await inv.row(first.id)).state == "RUNNING"
    assert [r["attempt"] for r in await _devruns(inv)] == [1]


async def test_second_event_outage_is_counted_and_then_recovers(inv: Inv) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.deliver(await inv.selected(first.id))
    run = await inv.selected(first.id)
    inv.open_fails = 1
    assert await inv.deliver(run) == ["failed"]  # counted, not an endless retry
    assert (await inv.row(first.id)).state == "RUNNING"
    assert await inv.deliver(run) == ["done"]
    assert await _state(inv, first.id) == ("INCOMPLETE", 1, "agent_not_available", False)
    [closed] = await _devruns(inv)
    assert (closed["state"], _ledger_month(inv)["day_agent_runs"]) == ("CLOSED", 1)


async def test_a_lasting_second_event_outage_ends_dead_and_keeps_the_run(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    await inv.deliver(await inv.selected(first.id))
    run = await inv.selected(first.id)
    await inv.sql("UPDATE spa.outbox SET failure_count = 4 WHERE id = :id", id=run.outbox_id)
    inv.open_fails = 1
    assert await inv.deliver(run) == ["dead"]
    assert await _state(inv, first.id) == ("FAILED", 1, "task_dead", False)
    assert (await inv.row(second.id)).in_flight
    assert [r["state"] for r in await _devruns(inv)] == ["CLAIMED"]  # left to the reconciler


class _LosesRow(Runs):
    """Runs whose row vanishes between takeover and close."""

    def __init__(self, base: Runs, inv: Inv) -> None:
        super().__init__(base._ledger)
        self._inv = inv

    async def close(self, rid: UUID, *args: Any, **kwargs: Any) -> Any:
        self._inv.ledger.store.delete(f"devrun:{rid}")
        return await super().close(rid, *args, **kwargs)


@pytest.mark.parametrize("case", ["reconciled", "missing", "drafted", "lost_during_close"])
async def test_recovered_or_unproven_runs_are_interrupted(inv: Inv, case: str) -> None:
    first, *_ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.deliver(await inv.selected(first.id))
    [run] = await _devruns(inv)
    key = f"devrun:{run['id']}"
    if case == "reconciled":
        inv.ledger.clock.advance(minutes=16)
        await Runs(inv.ledger.ledger()).reconcile()
    elif case == "missing":
        inv.ledger.store.delete(key)
    elif case == "drafted":
        inv.ledger.store.tamper(key, state="CLOSED", outcome="DRAFTED", reason=None)
    else:
        inv.runs_wrap = lambda runs: _LosesRow(runs, inv)
    assert await inv.deliver(await inv.selected(first.id)) == ["done"]
    assert await _state(inv, first.id) == ("FAILED", 1, "run_interrupted", False)


@pytest.mark.parametrize("stage", ["queued", "running"])
async def test_a_requester_without_the_permission_fails_as_actor_revoked(
    inv: Inv, stage: str
) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST_2, first.id)
    await inv.request(ANALYST, second.id)
    if stage == "running":
        await inv.deliver(await inv.selected(first.id))
    event = await inv.selected(first.id)
    await inv.sql("UPDATE spa.membership SET role = 'ap_clerk' WHERE subject_oid = :o", o=ANALYST_2)
    try:
        assert await inv.deliver(event) == ["refused"]
    finally:
        await inv.sql(
            "UPDATE spa.membership SET role = 'assurance_analyst' WHERE subject_oid = :o",
            o=ANALYST_2,
        )
    assert await _state(inv, first.id) == ("FAILED", 1, "actor_revoked", False)
    [task] = await inv.sql("SELECT outcome FROM spa.outbox WHERE id = :id", id=event.outbox_id)
    assert task.outcome == "unauthorized"  # the outbox audit keeps the distinct reason
    assert (await inv.row(second.id)).in_flight


async def test_an_unrelated_insert_failure_rolls_the_outcome_back(inv: Inv) -> None:
    first, second, _ = await _world(inv)
    await inv.request(ANALYST, first.id)
    await inv.request(ANALYST, second.id)
    waiting = await inv.row(second.id)
    # Another row already holds the dedup key the next selection would use.
    await inv.sql(
        "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, "
        "actor_service) VALUES (:id, :t, 'it_other', :d, 'SERVICE', 'it_service')",
        id=uuid4(), t=TENANT_A,
        d=f"investigation:{waiting.id}:1:0:{REQUESTED}",
    )  # fmt: skip
    await inv.deliver(await inv.selected(first.id))
    assert await inv.deliver(await inv.selected(first.id)) == ["retry"]  # not a slot conflict
    assert (await inv.row(first.id)).state == "RUNNING"  # the outcome rolled back with it
    assert not (await inv.row(second.id)).in_flight
