"""The reconciler (L1, L3): deadlines resolve everything; a sent attempt is never released."""

from spa.app.spend import DirectScope, spend_scope
from spa.app.spend_runs import Claimed, Runs
from spa.domain.ledger import Allocation, Month, Reservation, ResState, Run, RunState
from tests.unit.ledger.support import (
    INVESTIGATION,
    OUTBOX,
    TENANT,
    World,
    chat,
    embed,
    opened,
    running,
)


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


def reservations(world: World) -> list[Reservation]:
    return [Reservation.from_doc(d) for k, d in world.docs().items() if k.startswith("res:")]


async def test_sent_past_deadline_unknown_never_released() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
    world.clock.advance(minutes=5)
    counts = await Runs(world.ledger()).reconcile()
    (held,) = reservations(world)
    assert (held.state, counts["unknown"], counts["released"]) == (ResState.UNKNOWN, 1, 0)
    await Runs(world.ledger()).reconcile()
    assert reservations(world)[0].state is ResState.UNKNOWN


async def test_reserved_past_deadline_released() -> None:
    world = await opened()
    async with spend_scope(DirectScope("query_embedding")):
        await world.gate().reserve(embed())
    world.clock.advance(seconds=10)
    await Runs(world.ledger()).reconcile()
    assert reservations(world)[0].state is ResState.RESERVED  # not yet due
    world.clock.advance(minutes=1)
    await Runs(world.ledger()).reconcile()
    assert reservations(world)[0].state is ResState.RELEASED
    assert month(world).alloc[Allocation.DEV].direct_open == 0


async def test_claimed_expired_closed_returns_encumbrance() -> None:
    world = await opened()
    claim = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert isinstance(claim, Claimed)
    world.clock.advance(minutes=16)
    counts = await Runs(world.ledger()).reconcile()
    closed = Run.from_doc(world.docs()[f"devrun:{claim.run_id}"])
    assert (closed.state, closed.reason, counts["closed"]) == (RunState.CLOSED, "claim_expired", 1)
    assert month(world).alloc[Allocation.DEV].encumbered == 0
    assert month(world).day_agent_runs == 1  # the day's count is never returned


async def test_running_past_cleanup_deadline_closed() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        await gate.mark_sent(ticket)
    world.clock.advance(seconds=181)
    await Runs(world.ledger(), close_poll=0).reconcile()
    closed = Run.from_doc(world.docs()[f"devrun:{scope.run_id}"])
    assert (closed.state, closed.reason) == (RunState.CLOSED, "run_interrupted")
    dev = month(world).alloc[Allocation.DEV]
    assert (dev.encumbered, dev.unknown) == (0, reservations(world)[0].max_cost)


async def test_stranded_closing_resumed() -> None:
    world = await opened()
    scope = await running(world)
    world.store.tamper(f"devrun:{scope.run_id}", state="CLOSING", outcome="INCOMPLETE")
    counts = await Runs(world.ledger(), close_poll=0).reconcile()
    resumed = Run.from_doc(world.docs()[f"devrun:{scope.run_id}"])
    assert (resumed.state, resumed.outcome, counts["closed"]) == (RunState.CLOSED, "INCOMPLETE", 1)
    assert month(world).alloc[Allocation.DEV].encumbered == 0


async def test_reconciler_survives_restart() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
    before = month(world)
    restarted = World(store=world.store, snaps=world.snaps, clock=world.clock)  # new process
    assert month(restarted) == before
    restarted.clock.advance(minutes=5)
    await Runs(restarted.ledger()).reconcile()
    assert reservations(restarted)[0].state is ResState.UNKNOWN
    assert month(restarted).alloc[Allocation.DEV].unknown == reservations(restarted)[0].max_cost
