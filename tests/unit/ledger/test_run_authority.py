"""The ledger run row as the agent's run authority: RUNNING, bound, original deadline."""

import pytest

from spa.agent.ports import AgentRefusal, RunningRun
from spa.app.spend_runs import Claimed, Runs, TakeoverKind
from spa.domain.ledger import RUN_WALL_CLOCK
from tests.unit.ledger.support import (
    INVESTIGATION,
    NOW,
    OTHER_TENANT,
    OUTBOX,
    OUTBOX_2,
    TENANT,
    World,
    opened,
)


async def _claimed(world: World) -> Claimed:
    claim = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX_2, 1)
    assert isinstance(claim, Claimed)
    return claim


async def test_running_returns_the_original_deadline_and_generation() -> None:
    world = await opened()
    claim = await _claimed(world)
    runs = Runs(world.ledger())
    took = await runs.take_over(claim.run_id, TENANT, OUTBOX, 1)
    assert took.kind is TakeoverKind.STARTED
    found = await runs.running(claim.run_id, TENANT, OUTBOX, 1)
    assert found == RunningRun(took.generation, NOW + RUN_WALL_CLOCK)


@pytest.mark.parametrize(
    ("change", "expected"),
    [
        ("outbox", AgentRefusal.RUN_NOT_OWNED),
        ("lease", AgentRefusal.RUN_NOT_OWNED),
        ("tenant", AgentRefusal.RUN_NOT_OWNED),
        ("claimed", AgentRefusal.RUN_NOT_STARTED),
        ("missing", AgentRefusal.RUN_NOT_STARTED),
        ("closed", AgentRefusal.RUN_NOT_STARTED),
    ],
)
async def test_running_refuses_other_outbox_lease_tenant_or_state(
    change: str, expected: AgentRefusal
) -> None:
    world = await opened()
    claim = await _claimed(world)
    runs = Runs(world.ledger(), close_poll=0)
    rid, tenant, outbox, lease = claim.run_id, TENANT, OUTBOX, 1
    if change == "claimed":
        outbox = OUTBOX_2  # still bound to the claim's delivery, never taken over
    else:
        await runs.take_over(rid, TENANT, OUTBOX, 1)
    if change == "outbox":
        outbox = OUTBOX_2
    elif change == "lease":
        lease = 2
    elif change == "tenant":
        tenant = OTHER_TENANT
    elif change == "missing":
        rid = INVESTIGATION
    elif change == "closed":
        closed = await runs.close(rid, "INCOMPLETE", None, outbox_id=OUTBOX, lease_gen=1)
        assert closed.done
    assert await runs.running(rid, tenant, outbox, lease) is expected


async def test_the_deadline_is_never_restarted_by_a_repeated_same_lease_takeover() -> None:
    world = await opened()
    claim = await _claimed(world)
    runs = Runs(world.ledger())
    await runs.take_over(claim.run_id, TENANT, OUTBOX, 1)
    world.clock.advance(seconds=60)
    again = await runs.take_over(claim.run_id, TENANT, OUTBOX, 1)
    assert again.kind is TakeoverKind.STARTED
    found = await runs.running(claim.run_id, TENANT, OUTBOX, 1)
    assert isinstance(found, RunningRun)
    assert found.dispatch_deadline == NOW + RUN_WALL_CLOCK  # never restarted


async def test_a_newer_lease_interrupts_and_running_refuses() -> None:
    world = await opened()
    claim = await _claimed(world)
    runs = Runs(world.ledger())
    await runs.take_over(claim.run_id, TENANT, OUTBOX, 1)
    newer = await runs.take_over(claim.run_id, TENANT, OUTBOX, 2)
    assert newer.kind is TakeoverKind.INTERRUPTED
    assert await runs.running(claim.run_id, TENANT, OUTBOX, 1) is AgentRefusal.RUN_NOT_OWNED
    assert await runs.running(claim.run_id, TENANT, OUTBOX, 2) is AgentRefusal.RUN_NOT_STARTED
