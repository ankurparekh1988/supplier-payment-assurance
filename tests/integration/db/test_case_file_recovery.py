"""Recovering a started run's ledger close (design §8.6), through the real consumer.

A transient storage failure from the close is retried at most twice on the same lease,
each time after a successful renewal and before the run's original cleanup deadline.
Lost ownership, a failed renewal, a passed deadline and a close still waiting on sent
work are never retried; they keep today's counted failure and the reconciler.
"""

from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from uuid import UUID

import pytest

from spa.app.investigations import RunRequest, RunResult
from spa.app.ledger_store import LedgerUnavailableError
from spa.app.spend import Refused, RunScope, spend_scope
from spa.app.spend_runs import Closed, Runs, Takeover
from spa.app.tasks import Lease, LeaseLostError, Task
from spa.domain.ledger import Reservation, ResState
from tests.integration.db.ingest_env import ingest_db  # noqa: F401
from tests.integration.db.support import require_database
from tests.integration.db.test_case_file_outcomes import Compose, _run_event, cf, runner  # noqa: F401
from tests.integration.db.test_case_file_publication import (  # noqa: F401
    _drafts,
    _expire,
    _state,
    built,
    claimed,
    drive,
    start,
)
from tests.integration.db.test_investigations import Inv, inv  # noqa: F401
from tests.unit.ledger.support import chat

require_database()
pytestmark = pytest.mark.integration

CloseStep = Callable[..., Any]


class Renewals(list[int]):
    """One entry per lease renewal; once ``fail`` is set, the next renewal loses the lease."""

    fail = False
    on_renew: Callable[[], None] | None = None
    """Runs once, during the next renewal (after it succeeds)."""


class _Closes:
    """Wraps one delivery's runs: counts closes and renewals, and fails as scripted."""

    def __init__(self, cf: Inv, script: list[str], renewals: Renewals) -> None:  # noqa: F811
        self.cf, self.script, self.renewals = cf, script, renewals
        self.calls: list[int] = []
        """The renewal count seen at each close call."""

    def wrap(self, runs: Runs) -> Runs:
        closes = self
        real = runs.close

        async def close(*args: Any, **kwargs: Any) -> Closed:
            closes.calls.append(len(closes.renewals))
            step = closes.script.pop(0) if closes.script else "ok"
            if step == "before":
                raise LedgerUnavailableError("lost before the first write")
            if step == "after":
                closes.cf.ledger.store.fail_after_commit = True  # the first write commits
            if step == "refused":
                raise Refused("run_binding")
            if step == "pending":
                return Closed(done=False, outcome=None, reason=None)
            if step == "lose":
                closes.renewals.fail = True
                raise LedgerUnavailableError("lost")
            if step.startswith("edge"):
                # Fail 1 s before the original deadline; the renewal then takes 1 or 2 s.
                run = closes.cf.ledger.docs()[f"devrun:{args[0]}"]
                clock = closes.cf.ledger.clock
                clock.now = datetime.fromisoformat(run["cleanup_deadline"]) - timedelta(seconds=1)
                taken = int(step.removeprefix("edge"))
                closes.renewals.on_renew = lambda: clock.advance(seconds=taken)
                raise LedgerUnavailableError("lost just before the deadline")
            if step == "published":  # an integrity anomaly: published before apply ran
                await closes.cf.sql(
                    "UPDATE spa.case_file_draft SET status = 'PUBLISHED', published_at = now() "
                    "WHERE run_id = :r",
                    r=args[0],
                )
            if step == "late":
                closes.cf.ledger.clock.advance(minutes=10)  # past the cleanup deadline
                raise LedgerUnavailableError("lost")
            return await real(*args, **kwargs)

        runs.close = close  # type: ignore[method-assign]
        return runs


@pytest.fixture
def renewals(monkeypatch: pytest.MonkeyPatch) -> Renewals:
    seen = Renewals()
    real = Lease.renew

    async def renew(self: Lease) -> None:
        seen.append(1)
        if seen.fail:
            raise LeaseLostError("lease lost")
        await real(self)
        hook, seen.on_renew = seen.on_renew, None
        if hook is not None:
            hook()  # the renewal itself took this long

    monkeypatch.setattr(Lease, "renew", renew)
    return seen


@dataclass
class Rec:
    """One test's world: the investigation environment, its runner and the renewals."""

    cf: Inv
    runner: Compose
    renewals: Renewals

    def audits(self, action: str) -> list[Any]:
        docs = self.cf.ledger.docs().items()
        return [d for k, d in docs if k.startswith("audit:") and d["action"] == action]

    async def drafted_with(self, script: list[str]) -> tuple[Any, Any, _Closes, list[str]]:
        """Deliver a fresh DRAFTED run's event with the close failing as ``script`` says."""
        composed = self.runner()
        r = await claimed(self.cf)
        closes = _Closes(self.cf, script, self.renewals)
        self.cf.runs_wrap = closes.wrap
        try:
            seen = await _run_event(self.cf, r.row.case_id)
        finally:
            self.cf.runs_wrap = None
        return r, composed, closes, seen


@pytest.fixture
def rec(cf: Inv, runner: Compose, renewals: Renewals) -> Rec:  # noqa: F811
    return Rec(cf, runner, renewals)


async def test_transient_close_failure_finishes_on_the_same_lease(rec: Rec) -> None:
    r, composed, closes, seen = await rec.drafted_with(["before"])
    assert seen == ["done"]
    assert len(closes.calls) == 2
    assert composed.chat.calls == 1
    assert await _state(rec.cf, r) == ("DRAFTED", None, False)  # never FAILED(run_interrupted)
    assert [d.status for d in await _drafts(rec.cf, r)] == ["PUBLISHED"]
    assert len(rec.audits("run_closed")) == 1


@pytest.mark.parametrize("where", ["before", "after"])
async def test_close_retry_is_bounded_and_same_lease_only(rec: Rec, where: str) -> None:
    r, _, closes, seen = await rec.drafted_with([where, where])
    assert seen == ["done"]
    assert len(closes.calls) == 3
    # Exactly one renewal before each retry, and no other renewal between the closes.
    assert [b - a for a, b in zip(closes.calls, closes.calls[1:], strict=False)] == [1, 1]
    assert len(rec.audits("run_closed")) == 1
    assert [d.status for d in await _drafts(rec.cf, r)] == ["PUBLISHED"]


async def test_a_close_failing_every_time_stops_after_two_retries(rec: Rec) -> None:
    r, _, closes, seen = await rec.drafted_with(["before"] * 5)
    assert seen == ["failed"]  # today's counted failure; the reconciler finishes it
    assert len(closes.calls) == 3
    assert [d.status for d in await _drafts(rec.cf, r)] == ["PENDING"]


async def test_a_publication_that_updates_no_row_is_a_counted_failure(rec: Rec) -> None:
    # Missing evidence is FAILED(run_interrupted); an already published candidate on a
    # RUNNING investigation is an integrity failure, counted until the worker ends it DEAD.
    r, _, _, seen = await rec.drafted_with(["published"])
    assert seen == ["failed"]
    state = await _state(rec.cf, r)
    assert state != ("FAILED", "run_interrupted", False) and state[0] != "DRAFTED", state


async def test_close_after_takeover_is_refused_and_not_retried(rec: Rec) -> None:
    r, _, closes, seen = await rec.drafted_with(["refused"])
    assert seen == ["retry"]  # uncounted: the new lease owner closes the run
    assert len(closes.calls) == 1
    assert [d.status for d in await _drafts(rec.cf, r)] == ["PENDING"]


@pytest.mark.parametrize("end", ["lose", "late"])
async def test_a_failed_renewal_or_passed_deadline_ends_the_retry(rec: Rec, end: str) -> None:
    r, _, closes, seen = await rec.drafted_with([end])
    assert len(closes.calls) == 1
    assert seen == (["lease_lost"] if end == "lose" else ["failed"])
    assert [d.status for d in await _drafts(rec.cf, r)] == ["PENDING"]


async def test_pending_close_is_not_retried(rec: Rec) -> None:
    _, _, closes, seen = await rec.drafted_with(["pending"])
    assert seen == ["failed"]
    assert len(closes.calls) == 1


class _Drafted:
    """A runner that claims DRAFTED but writes no candidate at all."""

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        return RunResult("DRAFTED", None)


async def test_closed_drafted_without_candidate_fails_interrupted(cf: Inv) -> None:  # noqa: F811
    r = await claimed(cf)
    cf.runner = _Drafted()
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("FAILED", "run_interrupted", False)  # nothing manufactured
    assert await _drafts(cf, r) == []


class _ReserveThenCrash:
    """A runner that reserves one chat attempt under its run, never sends, then dies."""

    def __init__(self, cf: Inv) -> None:  # noqa: F811
        self.cf = cf
        self.tickets: list[str] = []

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        scope = RunScope(task.envelope.tenant_id, rid, task.envelope.outbox_id, lease.gen,
                         takeover.generation, lease.renew)  # fmt: skip
        async with spend_scope(scope):
            ticket = await self.cf.ledger.gate().reserve(chat())
        self.tickets.append(ticket.value)
        raise RuntimeError("worker lost")  # uncounted: the run event stays live


async def test_a_bound_run_closed_drafted_without_a_candidate_fails_interrupted(
    cf: Inv,  # noqa: F811
) -> None:
    # The binding exists but no draft was written: missing evidence, not an integrity failure.
    r = await claimed(cf)
    cf.runner = _Drafted()
    started: list[object] = []
    seen = await drive(cf, r, start(r, started))
    assert [getattr(o, "name", o) for o in started] == ["STARTED"]
    assert seen.delivered == ["done"]
    assert await _state(cf, r) == ("FAILED", "run_interrupted", False)
    assert await _drafts(cf, r) == []


async def test_a_valid_pending_candidate_publishes(rec: Rec) -> None:
    r, _, _, seen = await rec.drafted_with([])
    assert seen == ["done"]
    assert await _state(rec.cf, r) == ("DRAFTED", None, False)
    assert [d.status for d in await _drafts(rec.cf, r)] == ["PUBLISHED"]


async def test_interrupt_before_send_releases_and_fails_interrupted(cf: Inv) -> None:  # noqa: F811
    r = await claimed(cf)
    crashing = _ReserveThenCrash(cf)
    cf.runner = crashing
    assert await _run_event(cf, r.row.case_id) == ["retry"]
    cf.runner = None
    await _expire(cf, r)
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("FAILED", "run_interrupted", False)
    [ticket] = crashing.tickets
    held = Reservation.from_doc(cf.ledger.docs()[f"res:{ticket}"])
    assert held.state is ResState.RELEASED  # never sent, so nothing is owed


class _Recording:
    """A runner that records what the handler gave it and ends the run with nothing spent."""

    def __init__(self) -> None:
        self.seen: list[tuple[RunRequest, Runs]] = []

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        self.seen.append((request, runs))
        return RunResult("INCOMPLETE", "agent_not_available")


async def test_runner_gets_the_locked_request_and_this_deliverys_runs(cf: Inv) -> None:  # noqa: F811
    r = await claimed(cf)
    recording = _Recording()
    cf.runner = recording
    delivered: list[Runs] = []

    def keep(runs: Runs) -> Runs:
        delivered.append(runs)
        return runs

    cf.runs_wrap = keep
    try:
        assert await _run_event(cf, r.row.case_id) == ["done"]
    finally:
        cf.runs_wrap = None
    [(request, runs)] = recording.seen
    assert runs is delivered[-1]  # the same delivery's ledger, gate and authority
    row = r.row
    assert request == RunRequest(
        row.tenant_id, row.case_id, row.run_no, row.requester_directory, row.requester_oid
    )


async def test_non_started_takeovers_never_reach_the_runner(cf: Inv) -> None:  # noqa: F811
    r = await claimed(cf)
    cf.runner = _ReserveThenCrash(cf)
    assert await _run_event(cf, r.row.case_id) == ["retry"]
    recording = _Recording()
    cf.runner = recording
    await _expire(cf, r)
    assert await _run_event(cf, r.row.case_id) == ["done"]  # INTERRUPTED: closed, never run
    assert recording.seen == []
    assert await _state(cf, r) == ("FAILED", "run_interrupted", False)


@pytest.mark.parametrize("renewal", [1, 2])  # ends exactly at, or past, the deadline
async def test_a_renewal_reaching_the_deadline_ends_the_retry(rec: Rec, renewal: int) -> None:
    r, composed, closes, seen = await rec.drafted_with([f"edge{renewal}"])
    assert len(closes.calls) == 1  # no close is begun at or after the original deadline
    assert seen == ["failed"]  # today's counted failure; the reconciler finishes it
    assert composed.chat.calls == 1
    assert [d.status for d in await _drafts(rec.cf, r)] == ["PENDING"]
