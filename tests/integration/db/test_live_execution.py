"""The live runner through the real consumer: one approved request starts, once.

The model and screening are offline (the e2e worker's scripted chat and the fakes); the
reads, fenced steps, ledger, handler and consumer are the real ones under ``spa_worker``.
"""

import asyncio
import contextlib
import json
import logging
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from datetime import timedelta
from typing import Any
from uuid import UUID

import httpx
import pytest
from scripts.hosted.reconcile_calls import reconcile

from spa.adapters.metered import CHAT_PATH, PII_PATH, SHIELD_PATH, azure_clients
from spa.agent.ports import AgentRefusal, RunAuthority, RunBinding
from spa.agent.prompts import A5, DIRECT
from spa.agent.runner import RunOutput
from spa.app.ai import AiPorts, run_ref
from spa.app.call_evidence import match_calls, traced
from spa.app.case_file import RunUsage
from spa.app.investigations import RUN, RunRequest
from spa.app.ledger_store import LedgerUnavailableError
from spa.app.spend import Ledger
from spa.app.spend_runs import Runs, Takeover
from spa.app.tasks import CUTOFF_HIDE, Handler, Lease, Task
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
from tests.e2e.worker import _STEPS, MODEL, FixtureChat, _draft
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
from tests.unit.agent.rig import answer, calls, tool_call
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential
from tests.unit.ledger.mismatch import CONFIG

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
    _, chat, bound = live(FixedApproval((other,), DIRECT))
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("INCOMPLETE", "agent_not_available", False)
    assert _CountingReads.binds == 0  # never bound, so no agent read at all
    assert (chat.calls, _reservations(cf)) == (0, [])
    assert await cf.sql("SELECT 1 FROM spa.agent_run") == []
    assert not bound.stop_unverified


async def test_the_approved_run_starts_and_publishes(cf: Inv, live: Compose) -> None:  # noqa: F811
    r = await claimed(cf)
    live(FixedApproval((approval_digest(_request(r), DIRECT.version),), DIRECT))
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
    _, chat, _ = live(FixedApproval((digest,), DIRECT))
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
    metered: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    r = await claimed(cf)
    provider, bound = await metered("mismatch")
    real_stop, real_renew = Ledger.stop_for_mismatch, Lease.renew

    async def outage(self: Ledger, res_id: str, *, until: Any) -> bool:
        cf.ledger.store.unavailable = True
        try:
            return await real_stop(self, res_id, until=until)
        finally:
            cf.ledger.store.unavailable = False

    renewals: list[int] = []

    async def renew(self: Lease) -> None:
        renewals.append(1)
        await real_renew(self)

    closes: list[int] = []

    def failing(runs: Runs) -> Runs:
        async def close(*args: Any, **kwargs: Any) -> Any:
            closes.append(len(renewals))
            raise LedgerUnavailableError("down")

        runs.close = close  # type: ignore[method-assign]
        return runs

    monkeypatch.setattr(Ledger, "stop_for_mismatch", outage)
    monkeypatch.setattr(Lease, "renew", renew)
    cf.runs_wrap = failing
    try:
        delivered = await _run_event(cf, r.row.case_id)
    finally:
        cf.runs_wrap = None
    assert delivered == ["failed"]  # counted under a valid fence, not lease_lost
    assert len(closes) == 1  # never retried on this outcome
    assert len(renewals) == closes[0]  # no renewal after the close: none for a retry
    [task] = await cf.sql(
        "SELECT failure_count FROM spa.outbox WHERE id = :i",
        i=(await cf.selected(r.row.case_id)).outbox_id,
    )
    assert task.failure_count == 1
    assert bound.stop_unverified and consume_exit(bound) == 1
    assert provider.chats == 1  # no further provider send
    assert _states(cf, "chat") == ["UNKNOWN"]  # the liability is kept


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


# --- Real reads, the real metered adapters and the memory ledger, joined -----------------


def _facts(payload: dict[str, Any]) -> Any:
    user = payload["messages"][1]["content"]
    return json.loads(user[len("<facts>") : user.index("</facts>")])


class _Provider:
    """The offline Azure endpoints, scripted per scenario; records every request path."""

    def __init__(self, scenario: str) -> None:
        self.scenario, self.chats = scenario, 0
        self.paths: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.lstrip("/")
        self.paths.append(path)
        payload = json.loads(request.content)
        if path == SHIELD_PATH:
            docs = payload["documents"]
            attack = self.scenario == "attack"
            return httpx.Response(200, content=fixtures.body(
                fixtures.shield_body(False, [attack] * len(docs))))  # fmt: skip
        if path == PII_PATH:
            docs = payload["analysisInput"]["documents"]
            return httpx.Response(200, content=fixtures.body(
                fixtures.pii_body([(d["id"], []) for d in docs])))  # fmt: skip
        assert path == CHAT_PATH
        self.chats += 1
        if self.scenario.isdigit():
            return httpx.Response(int(self.scenario), content=b"{}")
        facts = _facts(payload)
        if self.chats == 1 and payload.get("tool_choice"):
            later = facts["flags"][-1]["later"]
            body = calls(tool_call(arguments=json.dumps({"payment_ref": later})))
        else:
            body = answer(_draft(facts))
        if self.scenario == "mismatch":
            body["model"] = "gpt-4o-2024-08-06"
        if self.scenario == "truncated":
            body["choices"][0]["finish_reason"] = "length"
        return httpx.Response(200, content=fixtures.body(body))


@pytest.fixture
async def metered(cf: Inv) -> AsyncIterator[Callable[..., Any]]:  # noqa: F811
    """Compose the live runner over the real metered adapters, scripted per scenario."""
    engine = agent_engine(target(cf.cluster, "spa_worker", DATABASE))
    stack = contextlib.AsyncExitStack()

    async def compose(
        scenario: str, credential: FakeCredential | None = None
    ) -> tuple[_Provider, ExecutionBound]:
        provider = _Provider(scenario)
        identity = credential or FakeCredential([])
        ports_for = await stack.enter_async_context(
            azure_clients(CONFIG, identity, transport=httpx.MockTransport(provider))
        )
        bound = ExecutionBound(asyncio.Event())
        prompt = DIRECT if scenario in ("attack", "truncated") or scenario.isdigit() else A5
        cf.runner = LiveRunner(
            lambda runs: PostgresAgentReads(engine, runs, clock=cf.ledger.clock), ports_for,
            EveryRun(prompt), bound, _STEPS, deployment="chat", clock=cf.ledger.clock,
        )  # fmt: skip
        return provider, bound

    try:
        yield compose
    finally:
        await stack.aclose()
        await engine.dispose()


def _states(cf: Inv, operation: str) -> list[str]:  # noqa: F811
    return sorted(d["state"] for d in _reservations(cf) if d["operation"] == operation)


def _closes(cf: Inv) -> int:  # noqa: F811
    docs = cf.ledger.docs().items()
    return sum(1 for k, d in docs if k.startswith("audit:") and d["action"] == "run_closed")


async def test_a5_drafts_through_real_reads_metered_adapters_and_the_ledger(
    cf: Inv,  # noqa: F811
    metered: Callable[[str], Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spa.agent")
    # One unambiguous pair: a case whose current revision cites exactly one flag.
    single = await cf.sql(
        "SELECT f.case_id FROM spa.case_flag f JOIN spa.review_case c "
        "ON c.id = f.case_id AND c.revision_no = f.revision_no "
        "GROUP BY f.case_id HAVING count(*) = 1"
    )
    case = next(c for c in cf.cases_a if c.id in {row.case_id for row in single})
    r = await claimed(cf, case.id)
    provider, bound = await metered("drafted")
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("DRAFTED", None, False)
    assert [d.status for d in await _drafts(cf, r)] == ["PUBLISHED"]
    assert provider.paths.count(CHAT_PATH) == 2
    assert PII_PATH in provider.paths and SHIELD_PATH in provider.paths  # names were screened
    assert _states(cf, "chat") == ["SETTLED", "SETTLED"]
    assert set(_states(cf, "shield")) == {"SETTLED"} and set(_states(cf, "pii")) == {"SETTLED"}
    assert _closes(cf) == 1
    [line] = [m for m in caplog.messages if m.startswith("agent.run_summary ")]
    assert " lookup_member=flag_later " in line and " request2_binds_lookup=true " in line
    run = traced(line)
    matches = match_calls(_reservations(cf), run)
    assert [m.status for m in matches] == ["matched"] * len(run.calls)
    assert [c.request_no for c in run.calls if c.operation == "chat"] == [1, 2]
    assert not bound.stop_unverified
    # The owner's reconciliation accepts the real producer's line and ledger as complete.
    result = reconcile(cf.ledger.docs(), line, run.run_ref, A5.version)
    assert result["status"] == "complete", result


@pytest.mark.parametrize(
    ("scenario", "code", "chat"),
    [
        ("mismatch", "model_mismatch", ["UNKNOWN"]),
        ("truncated", "model_malformed", ["SETTLED"]),
        ("attack", "screening_attack_detected", []),
        ("400", "model_unavailable", ["UNKNOWN"]),
        ("429", "model_unavailable", ["UNKNOWN"]),
        ("500", "model_unavailable", ["UNKNOWN"]),
    ],
)
async def test_live_runner_failures_close_once_with_the_right_reservations(
    cf: Inv,  # noqa: F811
    metered: Callable[[str], Any],
    scenario: str,
    code: str,
    chat: list[str],
) -> None:
    r = await claimed(cf)
    _, bound = await metered(scenario)
    delivered = await _run_event(cf, r.row.case_id)
    state = await _state(cf, r)
    assert (state[0], state[1]) == ("INCOMPLETE", code), (delivered, state)
    assert _states(cf, "chat") == chat
    assert _closes(cf) == 1
    assert await cf.sql("SELECT 1 FROM spa.agent_run") != []  # the approval was used
    if scenario == "mismatch":
        month = cf.ledger.docs()["month:2026-12"]
        assert (month["enabled"], month["disabled_reason"]) == (False, "model_mismatch")
        assert not bound.stop_unverified  # the stop was read back


async def test_a_run_that_raises_still_leaves_its_call_trail(
    cf: Inv,  # noqa: F811
    live: Compose,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spa.agent")
    r = await claimed(cf)
    live()

    async def lost(*args: Any, **kwargs: Any) -> RunOutput:
        raise RuntimeError("lease lost between calls")

    monkeypatch.setattr("spa.live.run_investigation", lost)
    assert await _run_event(cf, r.row.case_id) == ["retry"]
    [line] = [m for m in caplog.messages if m.startswith("agent.run_trail ")]
    run = traced(line)  # the same shape, so the owner's matching still works
    assert run.run_ref == run_ref(r.rid) and run.calls == []


async def test_an_unverified_stop_is_a_counted_failure_even_when_the_close_succeeds(
    cf: Inv,  # noqa: F811
    metered: Callable[[str], Any],
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spa.agent")
    r = await claimed(cf)
    provider, bound = await metered("mismatch")
    real = Ledger.stop_for_mismatch

    async def outage(self: Ledger, res_id: str, *, until: Any) -> bool:
        # The store is down only while the stop is confirmed; it is back for the close.
        cf.ledger.store.unavailable = True
        try:
            return await real(self, res_id, until=until)
        finally:
            cf.ledger.store.unavailable = False

    monkeypatch.setattr(Ledger, "stop_for_mismatch", outage)
    assert await _run_event(cf, r.row.case_id) == ["failed"]  # counted, though the close succeeded
    errors = [rec for rec in caplog.records if rec.getMessage().startswith("agent.stop_unverified")]
    assert [rec.levelno for rec in errors] == [logging.ERROR]
    assert errors[0].getMessage() == f"agent.stop_unverified run_ref={run_ref(r.rid)}"
    assert bound.stop_unverified and consume_exit(bound) == 1
    assert _closes(cf) == 1
    assert cf.ledger.docs()["month:2026-12"]["enabled"]  # the stop never landed: owner checks
    assert _states(cf, "chat") == ["UNKNOWN"]  # the liability stays at its maximum
    assert len(await cf.sql("SELECT 1 FROM spa.agent_run")) == 1  # the one approval is used
    # The next delivery replays the recorded close: no second send, no second start.
    monkeypatch.setattr(Ledger, "stop_for_mismatch", real)
    assert await _run_event(cf, r.row.case_id) == ["done"]  # the failure released the lease
    assert await _state(cf, r) == ("INCOMPLETE", "model_mismatch", False)
    assert provider.chats == 1
    assert len(await cf.sql("SELECT 1 FROM spa.agent_run")) == 1


async def test_a_confirmed_mismatch_stays_an_ordinary_outcome(
    cf: Inv,  # noqa: F811
    metered: Callable[[str], Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spa.agent")
    r = await claimed(cf)
    _, bound = await metered("mismatch")
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("INCOMPLETE", "model_mismatch", False)
    assert not bound.stop_unverified and consume_exit(bound) == 0
    assert not [m for m in caplog.messages if m.startswith("agent.stop_unverified")]


async def test_a_run_that_loses_its_lease_sends_and_publishes_nothing_more(
    cf: Inv,  # noqa: F811
    metered: Callable[..., Any],
) -> None:
    r = await claimed(cf)
    taken: list[object] = []

    class _TakenOverAfterReserving(FakeCredential):
        """A second worker takes the run over between the first send's reserve and dispatch."""

        async def get_token(self, *scopes: str, **kwargs: Any) -> Any:
            if not taken:
                assert [d["state"] for d in _reservations(cf)] == ["RESERVED"]
                await _expire(cf, r)
                taken.extend(await _run_event(cf, r.row.case_id))
            return await super().get_token(*scopes, **kwargs)

    provider, _ = await metered("takeover", _TakenOverAfterReserving([]))
    first = await _run_event(cf, r.row.case_id)
    assert taken == ["done"]  # the successor closed the run it took over
    assert first != ["done"], first  # the old owner finishes nothing
    assert provider.paths == []  # no provider request was ever sent
    assert [(d["operation"], d["state"]) for d in _reservations(cf)] == [("shield", "RELEASED")]
    assert await _drafts(cf, r) == []
    assert await _state(cf, r) == ("FAILED", "run_interrupted", False)
    [run] = await cf.sql("SELECT runner_outcome FROM spa.agent_run")
    assert run.runner_outcome is None
