"""One financial transfer per run, fenced claims and closes, recoverable interruption."""

import asyncio
from uuid import UUID

import pytest

from spa.app.ai import TextRecords, TokenUsage
from spa.app.prices import PRICE_VERSION, run_ceiling
from spa.app.spend import Refused, RunScope, spend_scope
from spa.app.spend_owner import verify
from spa.app.spend_runs import (
    Claimed,
    ClaimUnavailableError,
    Closed,
    Deferred,
    Runs,
    TakeoverKind,
)
from spa.domain.ledger import Allocation, Month, Quota, Reservation, ResState, Run, RunState
from tests.unit.ledger.support import (
    BUDGET,
    INVESTIGATION,
    OUTBOX,
    OUTBOX_2,
    TENANT,
    World,
    budget,
    chat,
    embed,
    opened,
    running,
    safety,
)

CEILING = run_ceiling(PRICE_VERSION)


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


def run(world: World, rid: UUID) -> Run:
    return Run.from_doc(world.docs()[f"devrun:{rid}"])


def audits(world: World, action: str) -> list[dict[str, object]]:
    docs = world.docs().items()
    return [dict(d) for k, d in docs if k.startswith("audit:") and d["action"] == action]


async def close(world: World, scope: RunScope, outcome: str, *, wait: bool = True) -> Closed:
    runs = Runs(world.ledger(), close_poll=0)
    return await runs.close(
        scope.run_id, outcome, None, outbox_id=scope.outbox_id, lease_gen=scope.lease_gen, wait=wait
    )


async def test_close_racing_recovery_transfers_once_and_keeps_the_exact_cap() -> None:
    cap = f"{CEILING / 1_000_000:.6f}"  # room for exactly one run
    world = await opened(
        file=budget(cap_total_usd=cap, allocations_usd={**BUDGET["allocations_usd"], "dev": cap})
    )
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(10, 0))  # 8 micro-USD (7.5, rounded up)
    paused, resume = asyncio.Event(), asyncio.Event()
    closer = Runs(world.ledger(), close_poll=0)
    scan = closer._children

    async def held_scan(rid: str) -> list[Reservation]:
        children = await scan(rid)
        if not paused.is_set():  # closer A stops after CLOSING, inside its child scan
            paused.set()
            await resume.wait()
        return children

    closer._children = held_scan  # type: ignore[method-assign]
    first = asyncio.create_task(
        closer.close(
            scope.run_id, "DRAFTED", None, outbox_id=scope.outbox_id, lease_gen=scope.lease_gen
        )
    )
    await paused.wait()
    world.clock.advance(seconds=181)
    await Runs(world.ledger(), close_poll=0).reconcile()  # recovery B finishes the run
    resume.set()
    a = await first
    dev = month(world).alloc[Allocation.DEV]
    assert (dev.settled, dev.encumbered) == (8, 0)
    assert min(dev.direct_open, dev.unknown, dev.settled, dev.encumbered) >= 0
    assert (a.done, a.outcome) == (True, "DRAFTED")  # the first recorded outcome, once
    assert len(audits(world, "run_closed")) == 1
    claimed = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 2, 0, OUTBOX, 1)
    assert claimed == Deferred("budget")  # 71,992 left: a full run no longer fits


async def test_a_zero_cost_f0_child_holds_close_until_it_resolves() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(safety(2))
        assert await gate.mark_sent(ticket)
        pending = await close(world, scope, "DRAFTED", wait=False)
        assert pending.done is False  # $0 open, but a child is still SENT
        assert run(world, scope.run_id).state is RunState.CLOSING
        await gate.settle(ticket, TextRecords(2))
    done = await close(world, scope, "DRAFTED", wait=False)
    assert done.done
    assert run(world, scope.run_id).state is RunState.CLOSED


async def test_a_sent_f0_child_is_resolved_by_timeout_then_the_run_closes() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(safety(2))
        assert await gate.mark_sent(ticket)
    world.clock.advance(seconds=181)
    await Runs(world.ledger(), close_poll=0).reconcile()
    child = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert child.state is ResState.UNKNOWN
    assert run(world, scope.run_id).state is RunState.CLOSED
    assert Quota.from_doc(world.docs()["quota:language:2026-12"]).used == 2


async def test_claim_reuse_needs_a_live_month_and_the_same_delivery() -> None:
    world = await opened()
    runs = Runs(world.ledger())
    first = await runs.claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 5)
    assert isinstance(first, Claimed)
    await world.owner().disable()
    assert await runs.claim(TENANT, INVESTIGATION, 1, 0, OUTBOX_2, 1) == Deferred("disabled")
    assert run(world, first.run_id).lease_gen == 5
    await world.snapshotter().run()
    await world.owner().enable("2026-12")
    for outbox, lease in ((OUTBOX_2, 1), (OUTBOX, 4)):  # another delivery, an older lease
        with pytest.raises(ClaimUnavailableError):
            await runs.claim(TENANT, INVESTIGATION, 1, 0, outbox, lease)
    assert await runs.claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 6) == first
    assert (run(world, first.run_id).lease_gen, month(world).day_agent_runs) == (6, 1)


async def test_lost_claim_response_debits_and_audits_once() -> None:
    world = await opened()
    world.store.fail_after_commit = True
    claim = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert isinstance(claim, Claimed)
    assert month(world).day_agent_runs == 1
    assert len(audits(world, "run_claim")) == 1


async def test_interruption_is_recoverable_before_it_is_returned() -> None:
    world = await opened()
    scope = await running(world)  # lease 1
    runs = Runs(world.ledger(), close_poll=0)
    took = await runs.take_over(scope.run_id, TENANT, scope.outbox_id, 2)
    assert took.kind is TakeoverKind.INTERRUPTED
    interrupted = run(world, scope.run_id)
    assert (interrupted.state, interrupted.outcome, interrupted.reason) == (
        RunState.CLOSING,
        "FAILED",
        "run_interrupted",
    )
    again = await runs.take_over(scope.run_id, TENANT, scope.outbox_id, 2)  # crash, retry
    assert again.kind is TakeoverKind.CLOSING
    with pytest.raises(Refused, match="run_binding"):  # the old caller can't close by ID
        await close(world, scope, "DRAFTED")
    # Nobody finishes it: the reconciler does, with the outcome the takeover recorded.
    await runs.reconcile()
    closed = run(world, scope.run_id)
    assert (closed.state, closed.outcome) == (RunState.CLOSED, "FAILED")
    replay = await runs.take_over(scope.run_id, TENANT, scope.outbox_id, 3)
    assert (replay.kind, replay.outcome) == (TakeoverKind.CLOSED, "FAILED")


async def test_run_state_changes_are_audited_in_their_transactions() -> None:
    world = await opened()
    scope = await running(world)
    await close(world, scope, "INCOMPLETE")
    assert [len(audits(world, a)) for a in ("run_claim", "run_start", "run_closing")] == [1, 1, 1]
    assert len(audits(world, "run_closed")) == 1
    assert (await world.snapshotter().run()).status == "OK"


async def test_a_malformed_row_never_stops_recovery_and_keeps_admission_blocked() -> None:
    world = await opened()
    gate = world.gate()
    from spa.app.spend import DirectScope

    async with spend_scope(DirectScope("query_embedding")):
        bad = await gate.reserve(embed())
    scope = await running(world)
    world.store.tamper(f"res:{bad.value}", state="BOGUS")
    world.clock.advance(seconds=181)
    counts = await Runs(world.ledger(), close_poll=0).reconcile()
    assert run(world, scope.run_id).state is RunState.CLOSED
    assert counts["skipped"] == 1
    ledger = world.ledger()
    assert (await verify(ledger)).status == "MISMATCH"
    with pytest.raises(Refused):
        async with spend_scope(DirectScope("query_embedding")):
            await ledger.reserve(embed())
