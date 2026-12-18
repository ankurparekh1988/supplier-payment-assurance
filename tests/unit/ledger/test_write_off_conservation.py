"""A write-off charges everything known, keeps the price lock and folds excess once."""

import pytest

from spa.app.ai import TokenUsage
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import verify
from spa.domain.ledger import Allocation, Month
from tests.unit.ledger.support import World, budget, chat, embed, opened, running, topup

DIRECT = DirectScope("query_embedding")


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


async def test_an_open_runs_overrun_is_written_off_in_full() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(25_000_000, 0))  # USD 12.10, run still open
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    after = month(world)
    assert after.alloc[Allocation.DEV].written_off >= 12_100_000  # not the USD 10 approved
    assert after.overrun_price_version == "v1"
    assert (await world.snapshotter().run()).status == "OK"
    with pytest.raises(Refused, match="overrun"):
        await world.owner().enable("2026-12")


async def test_an_under_charged_write_off_is_a_mismatch() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(25_000_000, 0))
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    doc = world.docs()["month:2026-12"]
    dev = {**doc["alloc"]["dev"], "written_off": 10_000_000}
    world.store.tamper("month:2026-12", alloc={**doc["alloc"], "dev": dev})
    assert "written_off:month:2026-12" in (await verify(world.ledger())).reasons


async def test_the_price_lock_survives_losing_the_month_before_a_snapshot() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())  # counted 5
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(6))  # a small estimator overrun
    world.store.delete("month:2026-12")  # lost before any snapshot saw the stop
    assert (await world.snapshotter().run()).status == "MISMATCH"
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert month(world).overrun_price_version == "v1"
    assert (await world.snapshotter().run()).status == "OK"
    with pytest.raises(Refused, match="overrun"):
        await world.owner().enable("2026-12")  # same price table: still refused


async def test_a_folded_excess_is_never_charged_again() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
    world.store.delete("month:2026-12")
    await world.snapshotter().run()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    await gate.settle(ticket, TokenUsage(100_000_000))  # late excess, recorded once
    await world.snapshotter().run()
    await world.owner().write_off([budget(), topup(1, "blob-0")], topup(2, "blob-1"))
    second = month(world).alloc[Allocation.DEV].written_off
    assert second == 25_799_999
    await world.snapshotter().run()
    chain = [budget(), topup(1, "blob-0"), topup(2, "blob-1")]
    await world.owner().write_off(chain, topup(3, "blob-2"))  # no activity in between
    assert month(world).alloc[Allocation.DEV].written_off == second
    assert (await world.snapshotter().run()).status == "OK"


async def test_a_covered_loss_of_an_open_runs_child_recovers_within_headroom() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    assert (await world.snapshotter().run()).status == "OK"
    world.store.delete(f"res:{ticket.value}")
    assert (await verify(world.ledger())).status == "MISMATCH"
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    verdict = await world.snapshotter().run()
    assert verdict.status == "OK", verdict.reasons  # the child and its run are covered
    await world.owner().enable("2026-12")
    async with spend_scope(DIRECT):
        assert (await world.gate().reserve(embed())).value


async def test_an_uncovered_loss_still_refuses() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    await world.snapshotter().run()
    world.store.delete(f"res:{ticket.value}")
    for _ in range(2):
        assert (await world.snapshotter().run()).status == "MISMATCH"
    with pytest.raises(Refused):
        await world.owner().enable("2026-12")
