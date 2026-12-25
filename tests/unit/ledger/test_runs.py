"""Development runs: claim, handoff, takeover, close, transfer (L18, L21, L22, L25, L26)."""

import asyncio

import pytest

from spa.app.ai import GateRefusedError, TokenUsage
from spa.app.prices import PRICE_VERSION, run_ceiling
from spa.app.spend import DirectScope, Refused, RunScope, spend_scope
from spa.app.spend_runs import (
    Claimed,
    ClaimUnavailableError,
    Closed,
    Deferred,
    Runs,
    TakeoverKind,
)
from spa.domain.ledger import Allocation, Month, Reservation, ResState, Run, RunState
from tests.unit.ledger.support import (
    BUDGET,
    INVESTIGATION,
    OTHER_TENANT,
    OUTBOX,
    OUTBOX_2,
    TENANT,
    World,
    budget,
    chat,
    embed,
    opened,
    running,
)

CEILING = run_ceiling(PRICE_VERSION)


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


def run(world: World, run_id: object) -> Run:
    return Run.from_doc(world.docs()[f"devrun:{run_id}"])


def runs(world: World) -> Runs:
    return Runs(world.ledger(), close_poll=0)


async def closing(world: World, scope: RunScope, outcome: str, reason: str | None = None) -> Closed:
    """Close as the delivery bound to the run."""
    return await runs(world).close(
        scope.run_id, outcome, reason, outbox_id=scope.outbox_id, lease_gen=scope.lease_gen
    )


async def test_claim_encumbers_and_counts_day_once() -> None:
    world = await opened()
    first = await runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    again = await runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 2)
    assert isinstance(first, Claimed) and again == first
    after = month(world)
    assert after.alloc[Allocation.DEV].encumbered == CEILING
    assert after.day_agent_runs == 1
    assert run(world, first.run_id).lease_gen == 2


async def test_61st_run_refused_atomically() -> None:
    world = await opened(file=budget(agent_runs_per_day=2))
    for n in (1, 2):
        assert isinstance(await runs(world).claim(TENANT, INVESTIGATION, n, 0, OUTBOX, 1), Claimed)
    assert await runs(world).claim(TENANT, INVESTIGATION, 3, 0, OUTBOX, 1) == Deferred("budget")
    assert month(world).day_agent_runs == 2
    assert month(world).alloc[Allocation.DEV].encumbered == 2 * CEILING


async def test_claim_deferred_when_disabled() -> None:
    world = await opened()
    await world.owner().disable()
    assert await runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1) == Deferred("disabled")


async def test_claim_races_direct_reservation_at_cap() -> None:
    cap = f"{(CEILING + 2) / 1_000_000:.6f}"
    allocations = {**BUDGET["allocations_usd"], "dev": cap}
    world = await opened(file=budget(cap_total_usd=cap, allocations_usd=allocations))

    async def direct() -> bool:
        try:
            async with spend_scope(DirectScope("query_embedding")):
                for _ in range(3):  # 1 micro-USD each
                    await world.gate().reserve(embed())
            return True
        except GateRefusedError:
            return False

    claim, _ = await asyncio.gather(
        runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1), direct()
    )
    dev = month(world).alloc[Allocation.DEV]
    assert dev.used() <= dev.cap
    assert isinstance(claim, Claimed | Deferred)


async def test_claim_reused_only_when_matching_unexpired() -> None:
    world = await opened()
    claim = await runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert isinstance(claim, Claimed)
    world.clock.advance(minutes=16)
    with pytest.raises(ClaimUnavailableError):
        await runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert month(world).day_agent_runs == 1


async def test_two_tenants_same_ids_two_runs() -> None:
    world = await opened()
    first = await runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    second = await runs(world).claim(OTHER_TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert isinstance(first, Claimed) and isinstance(second, Claimed)
    assert first.run_id != second.run_id
    with pytest.raises(Refused, match="run_tenant"):
        await runs(world).take_over(first.run_id, OTHER_TENANT, OUTBOX, 1)


async def test_handoff_claimed_to_running() -> None:
    world = await opened()
    claim = await runs(world).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert isinstance(claim, Claimed)
    took = await runs(world).take_over(claim.run_id, TENANT, OUTBOX_2, 7)
    assert took.kind is TakeoverKind.STARTED
    started = run(world, claim.run_id)
    assert (started.state, started.outbox_id, started.lease_gen) == (
        RunState.RUNNING,
        str(OUTBOX_2),
        7,
    )
    again = await runs(world).take_over(claim.run_id, TENANT, OUTBOX_2, 7)
    assert again.kind is TakeoverKind.STARTED


async def test_interrupted_running_rebound_and_closed() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
    took = await runs(world).take_over(scope.run_id, TENANT, scope.outbox_id, scope.lease_gen + 1)
    assert took.kind is TakeoverKind.INTERRUPTED
    async with spend_scope(scope):
        assert await gate.mark_sent(ticket) is False  # the old invocation can't dispatch
    closed = await runs(world).close(
        scope.run_id, "FAILED", "run_interrupted", outbox_id=scope.outbox_id, lease_gen=2
    )
    assert closed.done
    assert run(world, scope.run_id).state is RunState.CLOSED
    assert month(world).alloc[Allocation.DEV].encumbered == 0


async def test_closing_blocks_reserved_dispatch() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        close = asyncio.create_task(closing(world, scope, "DRAFTED"))
        sent = await gate.mark_sent(ticket)  # L26: either order is safe
        if sent:
            await gate.settle(ticket, TokenUsage(10, 5))
        await close
    held = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert held.state is (ResState.SETTLED if sent else ResState.RELEASED)
    assert run(world, scope.run_id).state is RunState.CLOSED


async def test_close_worked_example() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        tickets = [await gate.reserve(chat(str(i), 10)) for i in range(4)]
        for ticket in tickets[:3]:
            assert await gate.mark_sent(ticket)
        await gate.settle(tickets[0], TokenUsage(10, 5))
        await gate.unknown(tickets[1])
        world.clock.advance(seconds=200)  # the sent child passes its deadline
        await runs(world).reconcile()
    states = [Reservation.from_doc(world.docs()[f"res:{t.value}"]) for t in tickets]
    assert [s.state for s in states] == [
        ResState.SETTLED,
        ResState.UNKNOWN,
        ResState.UNKNOWN,
        ResState.RELEASED,
    ]
    dev = month(world).alloc[Allocation.DEV]
    assert dev.encumbered == 0
    assert dev.settled == states[0].actual_cost
    assert dev.unknown == states[1].max_cost + states[2].max_cost


async def test_overrun_run_transfers_full_liability() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(100_000, 50_000))  # far above the run budget
    await closing(world, scope, "FAILED", "overrun")
    after = month(world)
    actual = Reservation.from_doc(world.docs()[f"res:{ticket.value}"]).actual_cost or 0
    assert after.alloc[Allocation.DEV].settled == actual > CEILING
    assert (after.enabled, after.disabled_reason) == (False, "overrun")


async def test_late_settlement_after_close_moves_month_once() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):  # the invocation is still waiting on the provider
        ticket = await gate.reserve(chat())
        await gate.mark_sent(ticket)
        await gate.unknown(ticket)
        world.clock.advance(seconds=181)
        await runs(world).reconcile()  # the run is closed past its cleanup deadline
        assert run(world, scope.run_id).state is RunState.CLOSED
        held = month(world).alloc[Allocation.DEV].unknown
        await gate.settle(ticket, TokenUsage(10, 5))  # the genuine late reply (L22, L24)
        await world.gate().settle(ticket, TokenUsage(10, 5))  # a replay moves nothing
    dev = month(world).alloc[Allocation.DEV]
    settled = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert (dev.unknown, dev.settled) == (held - settled.max_cost, settled.actual_cost)


async def test_closing_resumed_by_takeover_after_crash_before_final() -> None:
    world = await opened()
    scope = await running(world)
    world.store.tamper(f"devrun:{scope.run_id}", state="CLOSING", outcome="DRAFTED")
    took = await runs(world).take_over(scope.run_id, TENANT, scope.outbox_id, scope.lease_gen + 1)
    assert took.kind is TakeoverKind.CLOSING
    closed = await runs(world).close(
        scope.run_id,
        "FAILED",
        "run_interrupted",
        outbox_id=scope.outbox_id,
        lease_gen=scope.lease_gen + 1,
    )
    assert (closed.done, closed.outcome) == (True, "DRAFTED")  # the first outcome wins
    assert month(world).alloc[Allocation.DEV].encumbered == 0
    again = await runs(world).take_over(scope.run_id, TENANT, scope.outbox_id, scope.lease_gen + 2)
    assert (again.kind, again.outcome) == (TakeoverKind.CLOSED, "DRAFTED")


async def test_more_than_eight_calls_refused() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        for i in range(8):
            await gate.reserve(chat(str(i), 1))
        with pytest.raises(GateRefusedError):
            await gate.reserve(chat("9", 1))


async def test_recorded_outcome_replayed_once() -> None:
    world = await opened()
    scope = await running(world)
    await closing(world, scope, "INCOMPLETE", "agent_not_available")
    before = month(world)
    took = await runs(world).take_over(scope.run_id, TENANT, scope.outbox_id, scope.lease_gen + 1)
    assert (took.kind, took.outcome, took.reason) == (
        TakeoverKind.CLOSED,
        "INCOMPLETE",
        "agent_not_available",
    )
    again = await closing(world, scope, "FAILED", "other")
    assert (again.done, again.outcome) == (True, "INCOMPLETE")  # replayed, not re-recorded
    assert month(world) == before


async def test_runs_gate_is_over_the_same_ledger() -> None:
    world = await opened()
    scope = await running(world)
    runs = Runs(world.ledger())
    async with spend_scope(scope):
        ticket = await runs.gate().reserve(chat())
    closed = await runs.close(
        scope.run_id, "INCOMPLETE", "agent_not_available",
        outbox_id=scope.outbox_id, lease_gen=scope.lease_gen,
    )  # fmt: skip
    assert closed.done
    # The close saw the gate's reservation as this run's child and released it.
    held = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert held.state is ResState.RELEASED
    assert runs.now() == world.clock()


async def test_takeover_carries_the_original_cleanup_deadline() -> None:
    world = await opened()
    scope = await running(world)
    runs = Runs(world.ledger())
    again = await runs.take_over(scope.run_id, scope.tenant_id, scope.outbox_id, scope.lease_gen)
    run = Run.from_doc(world.docs()[f"devrun:{scope.run_id}"])
    assert again.cleanup_deadline is not None
    assert again.cleanup_deadline.isoformat() == run.cleanup_deadline
