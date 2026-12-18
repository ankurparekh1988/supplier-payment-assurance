"""Regressions for the whole-branch review: generation, month boundaries, detection."""

from datetime import UTC, datetime

import pytest

from spa.app.ai import TextRecords, TokenUsage
from spa.app.ledger_store import Health
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import verify
from spa.app.spend_runs import Claimed, ClaimUnavailableError, Runs
from spa.domain.ledger import Allocation, Month, Quota, Run, RunState
from tests.unit.ledger.support import (
    INVESTIGATION,
    OUTBOX,
    TENANT,
    World,
    budget,
    chat,
    embed,
    opened,
    running,
    safety,
    topup,
)

DIRECT = DirectScope("query_embedding")


def month(world: World, key: str = "2026-12") -> Month:
    return Month.from_doc(world.docs()[f"month:{key}"])


async def test_c1_write_off_with_a_sent_run_child_recovers() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    world.clock.advance(seconds=200)
    await Runs(world.ledger(), close_poll=0).reconcile()
    assert Run.from_doc(world.docs()[f"devrun:{scope.run_id}"]).state is RunState.CLOSED
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")
    assert month(world).enabled
    del ticket


async def test_i1_malformed_entity_publishes_non_ok_and_stops_spending() -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        ticket = await world.gate().reserve(embed())
    world.store.tamper(f"res:{ticket.value}", state="BOGUS")
    verdict = await world.snapshotter().run()
    assert verdict.status == "MISMATCH"
    health = await world.snaps.health()
    assert health is not None and health.status == "MISMATCH"
    with pytest.raises(Refused):
        async with spend_scope(DIRECT):
            await world.ledger().reserve(embed())


@pytest.mark.parametrize("field", ["cap", "cap_total", "enabled", "day_agent_max", "purpose"])
async def test_i2_compare_detects_raised_limits_and_unauthorized_enable(field: str) -> None:
    world = await opened()
    if field == "enabled":
        await world.owner().disable()
        await world.snapshotter().run()
    doc = world.docs()["month:2026-12"]
    changes: dict[str, object] = {
        "cap": {"alloc": {**doc["alloc"], "dev": {**doc["alloc"]["dev"], "cap": 10**12}}},
        "cap_total": {"cap_total": 10**12},
        "enabled": {"enabled": True, "disabled_reason": None},
        "day_agent_max": {"day_agent_max": 1000},
        "purpose": {"direct_purposes": {"query_embedding": 10**12}},
    }[field]  # type: ignore[assignment]
    world.store.tamper("month:2026-12", **changes)
    assert (await world.snapshotter().run()).status == "MISMATCH"


async def test_i2_quota_limits_are_immutable() -> None:
    world = await opened()
    world.store.tamper("quota:language:2026-12", soft_cap=10**9)
    assert (await world.snapshotter().run()).status == "MISMATCH"


async def test_i2_a_real_enable_after_disable_is_legal() -> None:
    world = await opened()
    await world.owner().disable()
    await world.snapshotter().run()
    await world.owner().enable("2026-12")
    assert (await world.snapshotter().run()).status == "OK"


async def test_i3_kill_switch_after_overrun_still_needs_a_new_price_table() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(6))  # overrun
    await world.owner().disable()
    await world.snapshotter().run()
    with pytest.raises(Refused, match="overrun"):
        await world.owner().enable("2026-12")


async def test_i3_write_off_carries_the_overrun() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(6))
    await world.snapshotter().run()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    await world.snapshotter().run()
    with pytest.raises(Refused, match="overrun"):
        await world.owner().enable("2026-12")


async def test_i4_no_claim_close_to_month_end() -> None:
    world = await opened()
    world.clock.now = datetime(2026, 12, 31, 23, 40, tzinfo=UTC)  # 20 minutes left: fine
    await world.snapshotter().run()
    await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 9, 0, OUTBOX, 1)
    world.clock.now = datetime(2026, 12, 31, 23, 45, tzinfo=UTC)  # a run might not finish
    with pytest.raises(ClaimUnavailableError):
        await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)


async def test_i4_a_run_reserves_only_in_its_own_month() -> None:
    world = await opened()
    scope = await running(world)
    world.store.tamper(f"devrun:{scope.run_id}", month="2026-11")
    with pytest.raises(Refused, match="run_month"):
        async with spend_scope(scope):
            await world.ledger().reserve(chat())


async def test_i5_write_off_counts_surviving_entities() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(100_000_000))  # $15.80 against $10
    world.store.delete("month:2026-12")  # lost before any snapshot saw the overrun
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert month(world).alloc[Allocation.DEV].written_off >= 15_800_000


async def test_stale_lease_gen_never_rebinds() -> None:
    world = await opened()
    scope = await running(world, lease_gen=5)
    with pytest.raises(Refused, match="stale"):
        await Runs(world.ledger()).take_over(scope.run_id, TENANT, scope.outbox_id, 3)
    assert Run.from_doc(world.docs()[f"devrun:{scope.run_id}"]).lease_gen == 5


async def test_reconciler_continues_past_a_broken_item() -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        gate = world.gate()
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
    world.store.tamper(f"res:{ticket.value}", month="2026-10")  # its month row is gone
    claim = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert isinstance(claim, Claimed)
    world.clock.advance(minutes=16)
    await Runs(world.ledger(), close_poll=0).reconcile()
    assert Run.from_doc(world.docs()[f"devrun:{claim.run_id}"]).state is RunState.CLOSED


async def test_vanished_marker_is_never_covered() -> None:
    world = await opened()
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    await world.snapshotter().run()
    world.store.delete("budgetfile:2026-12:0")
    verdict = await world.snapshotter().run()
    assert "vanished:budgetfile:2026-12:0" in verdict.reasons


async def test_f0_extra_records_are_counted() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(2))
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TextRecords(5))
    assert Quota.from_doc(world.docs()["quota:language:2026-12"]).used == 5


async def test_future_dated_health_refused() -> None:
    world = await opened()
    latest = await world.snaps.latest_id()
    await world.snaps.publish(Health("OK", "2027-01-30T00:00:00+00:00", latest, {"2026-12": 0}))
    with pytest.raises(Refused, match="health"):
        async with spend_scope(DIRECT):
            await world.ledger().reserve(embed())


async def test_verify_retries_the_disable_after_a_conflict() -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        ticket = await world.gate().reserve(embed())
    await world.snapshotter().run()
    world.store.delete(f"res:{ticket.value}")

    def interleave(ops: object) -> None:
        world.store.tamper("month:2026-12", day=world.docs()["month:2026-12"]["day"])

    world.store.before_transact = interleave
    assert (await verify(world.ledger())).status == "MISMATCH"
    assert not month(world).enabled
