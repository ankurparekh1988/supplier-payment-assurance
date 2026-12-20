"""Terminal facts, pinned-day counts and F0 commitments are checked against evidence."""

import pytest

from spa.app.ai import TextRecords, TokenUsage
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import verify
from spa.app.spend_runs import Claimed, Deferred, Runs
from spa.domain.ledger import Allocation, Month, Quota
from tests.unit.ledger.support import (
    INVESTIGATION,
    OUTBOX,
    TENANT,
    World,
    budget,
    embed,
    opened,
    safety,
)

DIRECT = DirectScope("query_embedding")


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


def quota(world: World) -> Quota:
    return Quota.from_doc(world.docs()["quota:language:2026-12"])


def with_dev(world: World, **changes: int) -> dict[str, object]:
    doc = world.docs()["month:2026-12"]
    return {"alloc": {**doc["alloc"], "dev": {**doc["alloc"]["dev"], **changes}}}


async def test_a_balanced_edit_of_a_settled_reservation_and_its_month_is_a_mismatch() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed(["x" * 600]))
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(500))  # 79 micro-USD
    assert month(world).alloc[Allocation.DEV].settled == 79
    assert (await world.snapshotter().run()).status == "OK"
    world.store.tamper(f"res:{ticket.value}", actual_cost=0)
    world.store.tamper("month:2026-12", **with_dev(world, settled=0))
    verdict = await world.snapshotter().run()
    assert verdict.status == "MISMATCH"
    assert f"res_changed:res:{ticket.value}" in verdict.reasons


async def test_resetting_todays_run_count_is_a_mismatch_and_admits_nothing() -> None:
    world = await opened(file=budget(agent_runs_per_day=1))
    runs = Runs(world.ledger())
    assert isinstance(await runs.claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1), Claimed)
    await world.snapshotter().run()
    world.store.tamper("month:2026-12", day_agent_runs=0)
    ledger = world.ledger()
    assert (await verify(ledger)).status == "MISMATCH"
    assert await Runs(ledger).claim(TENANT, INVESTIGATION, 2, 0, OUTBOX, 1) == Deferred("disabled")


async def test_clearing_todays_f0_records_is_a_mismatch() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(100))
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TextRecords(100))
    await world.snapshotter().run()
    world.store.tamper("month:2026-12", day_f0={})
    ledger = world.ledger()
    verdict = await verify(ledger)
    assert "day_records:language:month:2026-12" in verdict.reasons
    with pytest.raises(Refused):
        async with spend_scope(DIRECT):
            await ledger.reserve(safety(1))  # record 101 is never admitted


async def test_clearing_reserved_monthly_records_is_a_mismatch() -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        await world.gate().reserve(safety(40))  # still outstanding
    await world.snapshotter().run()
    world.store.tamper("quota:language:2026-12", reserved=0)
    verdict = await world.snapshotter().run()
    assert "quota_records:language:2026-12" in verdict.reasons


@pytest.mark.parametrize("path", ["unknown_then_settled", "settled"])
async def test_excess_f0_records_are_charged_once_monthly_and_daily(path: str) -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(2))
        assert await gate.mark_sent(ticket)
        if path == "unknown_then_settled":
            await gate.unknown(ticket)
        await gate.settle(ticket, TextRecords(5))
        await gate.settle(ticket, TextRecords(5))  # a replay charges nothing more
    assert (quota(world).used, quota(world).reserved) == (5, 0)
    assert month(world).day_f0["language"] == 5
    assert month(world).disabled_reason == "overrun"  # more records than reserved
    assert (await world.snapshotter().run()).status == "OK"


async def test_an_authorized_day_change_compares_ok() -> None:
    world = await opened()
    assert isinstance(
        await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1), Claimed
    )
    async with spend_scope(DIRECT):
        await world.gate().reserve(safety(3))
    await world.snapshotter().run()
    world.clock.advance(hours=13)  # the next UTC day
    await world.snapshotter().run()
    async with spend_scope(DIRECT):
        await world.gate().reserve(safety(1))  # rolls the day: today's counts restart
    assert (month(world).day_agent_runs, month(world).day_f0) == (0, {"language": 1})
    assert (await world.snapshotter().run()).status == "OK"


async def test_a_surviving_child_of_a_lost_run_is_a_mismatch() -> None:
    from spa.app.spend_runs import Runs as RunOps
    from tests.unit.ledger.support import chat, running

    world = await opened()
    scope = await running(world)  # after the last good snapshot
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(16, 0))  # 12 micro-USD
    await RunOps(world.ledger(), close_poll=0).close(
        scope.run_id, "DRAFTED", None, outbox_id=scope.outbox_id, lease_gen=scope.lease_gen
    )
    assert month(world).alloc[Allocation.DEV].settled == 12
    world.store.delete(f"devrun:{scope.run_id}")
    world.store.tamper("month:2026-12", **with_dev(world, settled=0))
    verdict = await world.snapshotter().run()
    assert f"orphan:res:{ticket.value}" in verdict.reasons


async def test_resetting_an_unfolded_late_excess_is_a_mismatch() -> None:
    from tests.unit.ledger.support import topup

    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
    world.store.delete("month:2026-12")
    await world.snapshotter().run()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")
    await gate.settle(ticket, TokenUsage(100_000))
    assert month(world).alloc[Allocation.DEV].late_excess == 15_799
    world.store.tamper("month:2026-12", **with_dev(world, late_excess=0))  # before a snapshot
    verdict = await world.snapshotter().run()
    assert "late_excess:month:2026-12" in verdict.reasons


async def test_a_future_quota_generation_never_hides_charged_records() -> None:
    from tests.unit.ledger.support import BUDGET

    f0 = {"language": {"records_per_month": 40, "records_per_day": 40, "pre_reserved": {}}}
    world = await opened(file=budget(f0={**BUDGET["f0"], **f0}))
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(40))
        assert await gate.mark_sent(ticket)
    assert (await world.snapshotter().run()).status == "OK"
    world.store.tamper("quota:language:2026-12", reserved=0, generation=1)  # no write-off
    with pytest.raises(Refused, match="quota_generation"):  # the gate refuses at once
        async with spend_scope(DIRECT):
            await world.ledger().reserve(safety(1))
    verdict = await verify(world.ledger())
    assert "quota_generation:language:2026-12" in verdict.reasons
    await gate.settle(ticket, TextRecords(40))
    # The genuine outcome is still recorded; the erased commitment isn't taken again.
    assert (quota(world).used, quota(world).reserved) == (40, 0)
    assert "quota_generation:language:2026-12" in (await verify(world.ledger())).reasons
    world.clock.advance(days=1)
    assert (await world.snapshotter().run()).status == "MISMATCH"
    with pytest.raises(Refused):  # record 41 of 40 never
        async with spend_scope(DIRECT):
            await world.ledger().reserve(safety(1))
