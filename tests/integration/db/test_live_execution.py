"""The live runner through the real consumer: one approved request starts, once.

The model and screening are offline (the e2e worker's scripted chat and the fakes); the
reads, fenced steps, ledger, handler and consumer are the real ones under ``spa_worker``.
"""

import asyncio
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import pytest

from spa.agent.ports import AgentRefusal, RunAuthority, RunBinding
from spa.agent.prompts import DIRECT
from spa.agent.runner import RunOutput
from spa.app.ai import AiPorts
from spa.app.case_file import RunUsage
from spa.app.investigations import RUN, RunRequest
from spa.app.ledger_store import LedgerUnavailableError
from spa.app.spend_runs import Runs, Takeover
from spa.app.tasks import CUTOFF_HIDE, Handler, Task
from spa.db.agent_session import PostgresAgentReads, agent_engine
from spa.domain.envelope import seal
from spa.domain.states import InvestigationState
from spa.live import (
    AGENT_START_CUTOFF,
    Approval,
    EveryRun,
    ExecutionBound,
    FixedApproval,
    LiveRunner,
    approval_digest,
    consume_exit,
)
from spa.testing.ai_fake import FakeEmbedder, FakePii, FakeShield
from spa.worker.consume import consume
from tests.e2e.worker import _STEPS, MODEL, FixtureChat
from tests.integration.db.case_file_env import Running
from tests.integration.db.checkpoint_env import target
from tests.integration.db.ingest_env import DATABASE, ingest_db  # noqa: F401
from tests.integration.db.people import ANALYST
from tests.integration.db.support import require_database
from tests.integration.db.test_case_file_outcomes import _run_event, cf  # noqa: F401
from tests.integration.db.test_case_file_publication import (  # noqa: F401
    _drafts,
    _expire,
    _state,
    built,
    claimed,
    drive,
    start,
)
from tests.integration.db.test_investigations import KEY, Inv, inv  # noqa: F401

require_database()
pytestmark = pytest.mark.integration


class _CountingReads(PostgresAgentReads):
    binds: int = 0

    async def bind_run(
        self, task: Task, rid: UUID, lease_gen: int, takeover: Takeover
    ) -> RunBinding | AgentRefusal:
        type(self).binds += 1
        return await super().bind_run(task, rid, lease_gen, takeover)


class _CountingApproval:
    """Wraps an approval, counting how often a run asked it."""

    def __init__(self, inner: Approval) -> None:
        self.inner, self.asked = inner, 0

    @property
    def prompt(self) -> Any:
        return self.inner.prompt

    def digest(self, request: RunRequest) -> str | None:
        self.asked += 1
        return self.inner.digest(request)


Compose = Callable[..., tuple[LiveRunner, FixtureChat, ExecutionBound]]


@pytest.fixture
async def live(cf: Inv) -> AsyncIterator[Compose]:  # noqa: F811
    """Compose a live runner with offline ports as ``cf``'s agent, under a given approval."""
    engine = agent_engine(target(cf.cluster, "spa_worker", DATABASE))
    _CountingReads.binds = 0

    def compose(approval: Any = None) -> tuple[LiveRunner, FixtureChat, ExecutionBound]:
        chat = FixtureChat()
        bound = ExecutionBound(asyncio.Event())

        def reads(authority: RunAuthority) -> PostgresAgentReads:
            return _CountingReads(engine, authority, clock=cf.ledger.clock)

        runner = LiveRunner(
            reads, lambda gate: AiPorts(FakeShield(), FakePii(), FakeEmbedder(), chat),
            approval or EveryRun(DIRECT), bound, _STEPS, deployment=MODEL,
            clock=cf.ledger.clock, label=MODEL,
        )  # fmt: skip
        cf.runner = runner
        return runner, chat, bound

    try:
        yield compose
    finally:
        await engine.dispose()


def _request(r: Running, **changes: Any) -> RunRequest:
    row = r.row
    base = RunRequest(row.tenant_id, row.case_id, row.run_no, row.requester_directory,
                      row.requester_oid)  # fmt: skip
    return replace(base, **changes)


def _reservations(cf: Inv) -> list[Any]:  # noqa: F811
    return [d for k, d in cf.ledger.docs().items() if k.startswith("res:")]


async def test_unapproved_run_closes_agent_not_available_with_zero_reads_and_spend(
    cf: Inv,  # noqa: F811
    live: Compose,
) -> None:
    r = await claimed(cf)
    other = approval_digest(_request(r, run_no=r.row.run_no + 1), DIRECT.version)
    _, chat, bound = live(FixedApproval(other, DIRECT))
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("INCOMPLETE", "agent_not_available", False)
    assert _CountingReads.binds == 0  # never bound, so no agent read at all
    assert (chat.calls, _reservations(cf)) == (0, [])
    assert await cf.sql("SELECT 1 FROM spa.agent_run") == []
    assert not bound.stop_unverified


async def test_the_approved_run_starts_and_publishes(cf: Inv, live: Compose) -> None:  # noqa: F811
    r = await claimed(cf)
    live(FixedApproval(approval_digest(_request(r), DIRECT.version), DIRECT))
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("DRAFTED", None, False)
    [run] = await cf.sql("SELECT approval_digest, prompt_version FROM spa.agent_run")
    assert run.approval_digest == approval_digest(_request(r), DIRECT.version)
    assert run.prompt_version == DIRECT.version


async def test_one_approval_one_start_across_redeliveries(cf: Inv, live: Compose) -> None:  # noqa: F811
    first, second = cf.cases_a[0], cf.cases_a[1]
    used = await claimed(cf, first.id)
    # The next request for the second case, by the same analyst, and its approval.
    target = RunRequest(used.row.tenant_id, second.id, 1, used.row.requester_directory,
                        used.row.requester_oid)  # fmt: skip
    digest = approval_digest(target, DIRECT.version)
    # An earlier start already consumed this exact approval (UNIQUE per tenant).
    seen: list[object] = []
    await drive(cf, used, start(used, seen, approval_digest=digest))
    assert [getattr(o, "name", o) for o in seen] == ["STARTED"]
    r = await claimed(cf, second.id)
    assert _request(r) == target
    _, chat, _ = live(FixedApproval(digest, DIRECT))
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("INCOMPLETE", "agent_not_available", False)
    assert chat.calls == 0
    assert [d for d in _reservations(cf) if d.get("run_id") == str(r.rid)] == []


async def test_only_started_tries_to_consume_the_approval(cf: Inv, live: Compose) -> None:  # noqa: F811
    r = await claimed(cf)
    runner, _, _ = live()
    counting = _CountingApproval(EveryRun(DIRECT))
    runner._approval = counting

    def crash(handler: Handler) -> Handler:
        if handler.event_type != RUN:
            return handler

        async def apply(task: Task, prepared: object, scope: Any) -> object:
            raise RuntimeError("commit lost")  # the ledger closed DRAFTED; apply rolls back

        return replace(handler, apply=apply)

    cf.wrap = crash
    try:
        assert await _run_event(cf, r.row.case_id) == ["retry"]
    finally:
        cf.wrap = None
    assert counting.asked == 1
    await _expire(cf, r)
    assert await _run_event(cf, r.row.case_id) == ["done"]  # CLOSED: replayed
    assert counting.asked == 1  # the replay never asked
    assert await _state(cf, r) == ("DRAFTED", None, False)


async def test_interrupted_closing_and_closed_keep_their_outcomes_after_the_approval_is_removed(
    cf: Inv,  # noqa: F811
    live: Compose,
) -> None:
    r = await claimed(cf)
    runner, chat, _ = live()

    class _Lost:
        async def run(self, *args: Any) -> Any:
            await runner.run(*args)
            raise RuntimeError("worker lost")  # after the candidate, before the close

    cf.runner = _Lost()
    assert await _run_event(cf, r.row.case_id) == ["retry"]
    cf.runner = None  # the approval is gone: no runner is composed any more
    await _expire(cf, r)
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("FAILED", "run_interrupted", False)  # not agent_not_available
    assert chat.calls == 1


async def test_recorded_drafted_is_never_replaced_by_agent_not_available(
    cf: Inv,  # noqa: F811
    live: Compose,
) -> None:
    r = await claimed(cf)
    live()
    failing = [True]

    def wrap(handler: Handler) -> Handler:
        if handler.event_type != RUN:
            return handler

        async def apply(task: Task, prepared: object, scope: Any) -> object:
            applied = await handler.apply(task, prepared, scope)
            if failing:
                failing.clear()
                raise RuntimeError("commit lost")
            return applied

        return replace(handler, apply=apply)

    cf.wrap = wrap
    try:
        assert await _run_event(cf, r.row.case_id) == ["retry"]
    finally:
        cf.wrap = None
    cf.runner = None  # the approval is gone
    await _expire(cf, r)
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("DRAFTED", None, False)
    assert [d.status for d in await _drafts(cf, r)] == ["PUBLISHED"]


async def test_unconfirmed_stop_sets_stop_unverified(
    cf: Inv,  # noqa: F811
    live: Compose,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = await claimed(cf)
    _, _, bound = live()

    async def mismatched(*args: Any, **kwargs: Any) -> RunOutput:
        usage = RunUsage(None, 1, 3, None, None, None, None, None, None)
        return RunOutput(InvestigationState.INCOMPLETE, "model_mismatch", (), None, None, None,
                         usage, False)  # fmt: skip

    monkeypatch.setattr("spa.live.run_investigation", mismatched)
    await _run_event(cf, r.row.case_id)
    assert bound.stop_unverified


async def test_summary_marks_registration_only_after_the_candidate_commits(
    cf: Inv,  # noqa: F811
    live: Compose,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spa.agent")
    r = await claimed(cf)
    live()

    async def refused(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("candidate step lost")

    monkeypatch.setattr(_STEPS, "candidate", refused)
    assert await _run_event(cf, r.row.case_id) == ["retry"]
    [line] = [m for m in caplog.messages if m.startswith("agent.run_summary ")]
    assert " registered=none " in line


# --- The execution bound and the exit (design §9.3, plan Task 9) ------------------------


async def test_a_run_after_the_cutoff_is_hidden_without_a_lease(cf: Inv) -> None:  # noqa: F811
    r = await claimed(cf)
    clock = [0.0]
    bound = ExecutionBound(asyncio.Event(), clock=lambda: clock[0])
    clock[0] = AGENT_START_CUTOFF.total_seconds() + 1
    cf.admit = bound.admits
    event = await cf.selected(r.row.case_id)
    [before] = await cf.sql("SELECT lease_gen FROM spa.outbox WHERE id = :i", i=event.outbox_id)
    assert await _run_event(cf, r.row.case_id) == ["deferred"]
    [after] = await cf.sql("SELECT lease_gen FROM spa.outbox WHERE id = :i", i=event.outbox_id)
    assert after.lease_gen == before.lease_gen  # never acquired
    assert cf.queue.hidden == [CUTOFF_HIDE]
    assert (await cf.row(r.row.case_id)).state == "RUNNING"  # the next execution runs it


async def test_requested_events_are_handled_until_a_run_enters(cf: Inv, live: Compose) -> None:  # noqa: F811
    first, second = cf.cases_a[0], cf.cases_a[1]
    _, _, bound = live()
    cf.admit = bound.admits
    r = await claimed(cf, first.id)  # a requested event, handled before any run
    assert await _run_event(cf, r.row.case_id) == ["done"]  # the run enters and ends
    assert await cf.request(ANALYST, second.id) is not None
    waiting = await cf.selected(second.id)
    assert await cf.deliver(waiting) == ["deferred"]  # nothing more in this execution


async def test_one_run_per_execution(cf: Inv, live: Compose) -> None:  # noqa: F811
    r = await claimed(cf)
    stop = asyncio.Event()
    _, _, bound = live()
    bound._stop = stop
    cf.admit = bound.admits
    run_event = await cf.selected(r.row.case_id)
    cf.queue.sent[:] = [seal(run_event, KEY), seal(run_event, KEY)]
    handled = await consume(cf.consumer(), cf.queue, stop, timedelta(seconds=30))
    assert handled == 1  # the run entered, so the loop stopped
    assert len(cf.queue.sent) == 1  # the second message was never received


async def test_stop_unverified_exits_non_zero_through_consume_even_if_close_fails(
    cf: Inv,  # noqa: F811
    live: Compose,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = await claimed(cf)
    _, _, bound = live()

    async def mismatched(*args: Any, **kwargs: Any) -> RunOutput:
        usage = RunUsage(None, 1, 3, None, None, None, None, None, None)
        return RunOutput(InvestigationState.INCOMPLETE, "model_mismatch", (), None, None, None,
                         usage, False)  # fmt: skip

    monkeypatch.setattr("spa.live.run_investigation", mismatched)
    cf.runs_wrap = _failing_close
    try:
        assert await _run_event(cf, r.row.case_id) == ["failed"]  # the close never finished
    finally:
        cf.runs_wrap = None
    assert consume_exit(bound) == 1


async def test_ordinary_counted_failure_keeps_its_current_exit(cf: Inv, live: Compose) -> None:  # noqa: F811
    r = await claimed(cf)
    _, _, bound = live()
    cf.runs_wrap = _failing_close
    try:
        assert await _run_event(cf, r.row.case_id) == ["failed"]
    finally:
        cf.runs_wrap = None
    assert consume_exit(bound) == 0
    assert consume_exit(None) == 0  # fake mode: no bound at all


def _failing_close(runs: Runs) -> Runs:
    async def close(*args: Any, **kwargs: Any) -> Any:
        raise LedgerUnavailableError("down")

    runs.close = close  # type: ignore[method-assign]
    return runs
