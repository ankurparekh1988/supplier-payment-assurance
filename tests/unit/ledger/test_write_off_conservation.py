"""A write-off charges everything known, keeps the price lock and folds excess once."""

import pytest

from spa.app.ai import TokenUsage
from spa.app.prices import PRICE_VERSION
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import verify
from spa.domain.ledger import Allocation, Month, Quota
from tests.unit.ledger.support import (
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


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


async def test_an_open_runs_overrun_is_written_off_in_full() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(16_000_000, 0))  # USD 12.00, run still open
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    after = month(world)
    assert after.alloc[Allocation.DEV].written_off >= 12_000_000  # not the USD 10 approved
    assert after.overrun_price_version == PRICE_VERSION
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
    assert month(world).overrun_price_version == PRICE_VERSION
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


async def _lose_sent_f0(world: World, *, lose_reservation: bool) -> str:
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(40))
        assert await gate.mark_sent(ticket)
    assert (await world.snapshotter().run()).status == "OK"
    if lose_reservation:
        world.store.delete(f"res:{ticket.value}")
    world.store.tamper("quota:language:2026-12", reserved=0)
    assert (await verify(world.ledger())).status == "MISMATCH"
    return ticket.value


@pytest.mark.parametrize("lose_reservation", [True, False])
async def test_an_unprovable_f0_quota_is_exhausted_through_checked_recovery(
    lose_reservation: bool,
) -> None:
    world = await opened()
    await _lose_sent_f0(world, lose_reservation=lose_reservation)
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    language = Quota.from_doc(world.docs()["quota:language:2026-12"])
    assert (language.used, language.generation) == (language.soft_cap, 1)
    replayed = world.docs()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert world.docs() == replayed  # replay changes nothing
    verdict = await world.snapshotter().run()
    assert verdict.status == "OK", verdict.reasons
    await world.owner().enable("2026-12")
    world.clock.advance(hours=13)  # the next day: only the monthly quota can refuse
    await world.snapshotter().run()
    with pytest.raises(Refused, match="quota"):
        async with spend_scope(DIRECT):
            await world.ledger().reserve(safety(1))


async def test_a_snapshotted_open_run_overrun_is_written_off_once_after_loss() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(16_000_000, 0))  # USD 12.00 in an open run
    assert (await world.snapshotter().run()).status == "OK"
    world.store.delete(f"devrun:{scope.run_id}")
    world.store.delete(f"res:{ticket.value}")
    assert (await verify(world.ledger())).status == "MISMATCH"
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    after = month(world)
    assert after.alloc[Allocation.DEV].written_off == 12_000_000  # once, not budget + excess
    assert after.overrun_price_version == PRICE_VERSION
    verdict = await world.snapshotter().run()
    assert verdict.status == "OK", verdict.reasons  # recovered without another top-up
    with pytest.raises(Refused, match="overrun"):
        await world.owner().enable("2026-12")


@pytest.mark.parametrize("kind", ["prompt_tokens", "f0_records"])
async def test_an_earlier_generation_estimator_overrun_stops_with_no_money_owed(
    kind: str,
) -> None:
    from spa.app.ai import TextRecords

    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed() if kind == "prompt_tokens" else safety(2))
        assert await gate.mark_sent(ticket)
    world.store.delete("month:2026-12")
    await world.snapshotter().run()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")
    before = month(world).alloc[Allocation.DEV]
    usage = TokenUsage(6) if kind == "prompt_tokens" else TextRecords(5)
    await gate.settle(ticket, usage)  # 6 tokens vs 5 counted, or 5 records vs 2
    await gate.settle(ticket, usage)  # replay
    after = month(world)
    assert (after.enabled, after.disabled_reason, after.overrun_price_version) == (
        False,
        "overrun",
        PRICE_VERSION,
    )
    assert after.alloc[Allocation.DEV] == before  # no extra dollar liability
    assert (await world.snapshotter().run()).status == "OK"


async def test_an_f0_loss_recovery_keeps_proven_day_use_and_the_stop() -> None:
    from spa.app.ai import TextRecords

    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(100))  # the whole day
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TextRecords(101))  # one more than reserved
    assert (await world.snapshotter().run()).status == "OK"
    world.store.delete("month:2026-12")
    assert (await verify(world.ledger())).status == "MISMATCH"
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    after = month(world)
    assert (after.day_f0["language"], after.overrun_price_version) == (101, PRICE_VERSION)
    verdict = await world.snapshotter().run()
    assert verdict.status == "OK", verdict.reasons  # recovery accepts its own evidence
    for _ in range(2):
        with pytest.raises(Refused, match="overrun"):  # a valid snapshot never clears it
            await world.owner().enable("2026-12")
        world.clock.advance(hours=25)
        assert (await world.snapshotter().run()).status == "OK"
    assert Quota.from_doc(world.docs()["quota:language:2026-12"]).used >= 101


@pytest.mark.parametrize(
    ("lost", "rollover"),
    [("quota", False), ("month", False), ("quota", True)],
    ids=["rebuilt_quota", "kept_quota", "rebuilt_after_rollover"],
)
async def test_a_late_f0_excess_after_a_write_off_counts_on_its_pinned_day(
    lost: str, rollover: bool
) -> None:
    from spa.app.ai import TextRecords

    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(100))  # the whole day, sent, outcome pending
        assert await gate.mark_sent(ticket)
    assert (await world.snapshotter().run()).status == "OK"
    world.store.delete("quota:language:2026-12" if lost == "quota" else "month:2026-12")
    assert (await verify(world.ledger())).status == "MISMATCH"
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")  # within headroom
    if rollover:  # another day's spending moves the pinned day first
        world.clock.advance(hours=13)
        assert (await world.snapshotter().run()).status == "OK"
        async with spend_scope(DIRECT):
            other = await gate.reserve(embed())
            assert await gate.mark_sent(other)
            await gate.settle(other, TokenUsage(5))
    await gate.settle(ticket, TextRecords(101))  # one more than it reserved
    settled = world.docs()
    await gate.settle(ticket, TextRecords(101))  # replay
    assert world.docs() == settled
    after = month(world)
    assert (after.enabled, after.disabled_reason, after.overrun_price_version) == (
        False,
        "overrun",
        PRICE_VERSION,
    )
    assert after.day_f0.get("language", 0) == (0 if rollover else 101)  # never another day
    language = Quota.from_doc(world.docs()["quota:language:2026-12"])
    if lost == "quota":  # the rebuilt allowance stays exhausted
        assert (language.used, language.generation) == (language.soft_cap, 1)
    else:
        assert language.used == 101
    for _ in range(2):
        verdict = await world.snapshotter().run()
        assert verdict.status == "OK", verdict.reasons  # no second write-off or top-up
        with pytest.raises(Refused, match="overrun"):
            await world.owner().enable("2026-12")
        world.clock.advance(hours=25)
