"""Loss, snapshots and write-off (CR-2 as corrected by R160-02, R161-02 and R162)."""

from dataclasses import replace
from typing import Any

import pytest

from spa.app.ai import TokenUsage
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import verify
from spa.domain.ledger import Allocation, Month, Quota, Reservation, ResState
from spa.domain.ledger_compare import compare
from tests.unit.ledger.support import World, budget, embed, opened, safety, topup

DIRECT = DirectScope("query_embedding")
ALLOWANCE = 10_000_000


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


async def sent(world: World, gate: Any = None) -> tuple[Any, Any]:
    gate = gate or world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
    return gate, ticket


async def lose_month_and_write_off(
    world: World, n: int = 1, dev: str = "3.00", *, vanish: str | None = None
) -> None:
    """Lose the month row (and optionally another row), stop, and write off with top-up ``n``."""
    world.store.delete("month:2026-12")
    if vanish is not None:
        world.store.delete(vanish)
    assert (await world.snapshotter().run()).status == "MISMATCH"
    chain = [budget()] + [topup(i, f"blob-{i - 1}") for i in range(1, n)]
    await world.owner().write_off(chain, topup(n, f"blob-{n - 1}", dev=dev))


async def test_snapshot_writes_health_ok() -> None:
    world = await opened()
    health = await world.snaps.health()
    assert health is not None
    assert (health.status, health.generations) == ("OK", {"2026-12": 0})
    assert health.snapshot_id == await world.snaps.latest_id()


async def test_compare_accepts_legal_late_settlement() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
        await gate.unknown(ticket)
        assert (await world.snapshotter().run()).status == "OK"
        await gate.settle(ticket, TokenUsage(1))  # lower than held: legal (L24)
    assert (await world.snapshotter().run()).status == "OK"


async def test_compare_detects_vanished_reservation() -> None:
    world = await opened()
    _, ticket = await sent(world)
    await world.snapshotter().run()
    world.store.delete(f"res:{ticket.value}")
    verdict = await world.snapshotter().run()
    assert verdict.status == "MISMATCH"
    assert f"vanished:res:{ticket.value}" in verdict.reasons


async def test_compare_detects_decreased_counter() -> None:
    world = await opened()
    await sent(world)
    await world.snapshotter().run()
    world.store.tamper(
        "month:2026-12",
        alloc={
            **world.docs()["month:2026-12"]["alloc"],
            "dev": {**world.docs()["month:2026-12"]["alloc"]["dev"], "direct_open": 0},
        },
    )
    assert (await world.snapshotter().run()).status == "MISMATCH"


async def test_compare_retries_concurrent_scan_then_uncertain_refuses() -> None:
    world = await opened()
    original = world.store.get

    async def moving(keys: Any) -> Any:  # the month changes under every scan
        world.store.tamper("month:2026-12", changed_at=world.docs()["month:2026-12"]["changed_at"])
        return await original(keys)

    world.store.get = moving  # type: ignore[method-assign]
    ledger = world.ledger()
    assert (await verify(ledger)).status == "UNCERTAIN"
    world.store.get = original  # type: ignore[method-assign]
    with pytest.raises(Refused, match="compare_uncertain"):
        async with spend_scope(DIRECT):
            await ledger.reserve(embed())


async def test_confirmed_mismatch_disables_month() -> None:
    world = await opened()
    _, ticket = await sent(world)
    await world.snapshotter().run()
    world.store.delete(f"res:{ticket.value}")
    assert (await verify(world.ledger())).status == "MISMATCH"
    assert (month(world).enabled, month(world).disabled_reason) == (False, "snapshot_mismatch")


async def test_missing_snapshot_after_first_enable_refuses() -> None:
    world = await opened()
    world.snaps.snapshots.clear()
    world.snaps.current_health = None
    with pytest.raises(Refused, match="health_missing"):
        async with spend_scope(DIRECT):
            await world.ledger().reserve(embed())


async def test_snapshots_append_only_and_failed_compare_published_non_ok() -> None:
    world = await opened()
    _, ticket = await sent(world)
    await world.snapshotter().run()
    good = await world.snaps.latest_id()
    world.store.delete(f"res:{ticket.value}")
    await world.snapshotter().run()
    health = await world.snaps.health()
    assert health is not None and health.status == "MISMATCH"
    assert await world.snaps.latest_id() == good  # the bad state never became a baseline
    assert [s.predecessor for s in world.snaps.snapshots[1:]] == [
        s.id for s in world.snaps.snapshots[:-1]
    ]


async def test_vanished_row_stays_mismatch_without_covering_write_off() -> None:
    world = await opened()
    _, ticket = await sent(world)
    await world.snapshotter().run()
    world.store.delete(f"res:{ticket.value}")
    for _ in range(2):
        assert (await world.snapshotter().run()).status == "MISMATCH"


async def test_loss_end_to_end_write_off_snapshot_enable() -> None:
    world = await opened()
    _, ticket = await sent(world)
    await world.snapshotter().run()  # the reservation is in the last good snapshot
    await lose_month_and_write_off(world, vanish=f"res:{ticket.value}")
    lost = month(world)
    assert (lost.generation, lost.enabled, lost.disabled_reason) == (1, False, "written_off")
    with pytest.raises(Refused):
        await world.owner().enable("2026-12")  # no checked snapshot yet
    assert (await world.snapshotter().run()).status == "OK"  # covered by the write-off
    await world.owner().enable("2026-12")
    async with spend_scope(DIRECT):
        ticket = await world.gate().reserve(embed())  # within the top-up's headroom
    dev = month(world).alloc[Allocation.DEV]
    assert dev.written_off == ALLOWANCE
    assert dev.cap == ALLOWANCE + 3_000_000
    assert ticket.value


async def test_write_off_charges_cumulative_allowance_or_higher_known() -> None:
    world = await opened()
    gate, ticket = await sent(world)
    await gate.settle(ticket, TokenUsage(10_000_000_000))  # far over the allowance
    known = month(world).alloc[Allocation.DEV].used()
    await world.snapshotter().run()
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    dev = month(world).alloc[Allocation.DEV]
    assert dev.written_off == known > ALLOWANCE
    assert (dev.late_excess, dev.settled) == (0, 0)


async def test_write_off_exhausts_day_runs_and_f0() -> None:
    world = await opened()
    await lose_month_and_write_off(world)
    after = month(world)
    assert after.day_agent_runs == after.day_agent_max == 60
    assert after.day_f0 == after.day_f0_max


async def test_topup_cannot_restore_todays_runs() -> None:
    world = await opened()
    await lose_month_and_write_off(world)
    await world.snapshotter().run()
    await world.owner().enable("2026-12")
    from spa.app.spend_runs import Deferred, Runs
    from tests.unit.ledger.support import INVESTIGATION, OUTBOX, TENANT

    claimed = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert claimed == Deferred("budget")


@pytest.mark.parametrize("damage", ["deleted", "rolled_back"])
async def test_unprovable_f0_quota_exhausted_and_topup_grants_none(damage: str) -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        gate = world.gate()
        ticket = await gate.reserve(safety(2))
        await gate.mark_sent(ticket)
        await gate.unknown(ticket)
    await world.snapshotter().run()
    if damage == "deleted":
        world.store.delete("quota:language:2026-12")
    else:
        world.store.tamper("quota:language:2026-12", used=0)  # less than the snapshot shows
    await lose_month_and_write_off(world)
    lost = Quota.from_doc(world.docs()["quota:language:2026-12"])
    kept = Quota.from_doc(world.docs()["quota:content_safety:2026-12"])
    assert lost.used == lost.soft_cap
    assert kept.used == 0  # provable from the snapshot: kept
    await world.snapshotter().run()
    await world.owner().enable("2026-12")
    world.clock.advance(hours=13)  # a new day, so only the month quota can refuse
    await world.snapshotter().run()
    from spa.app.ai import GateRefusedError

    with pytest.raises(GateRefusedError):
        async with spend_scope(DIRECT):
            await world.gate().reserve(safety(1))


async def test_topup_chain_broken_or_reused_refused() -> None:
    world = await opened()
    await world.owner().disable()
    with pytest.raises(Refused, match="chain"):
        await world.owner().write_off([budget()], topup(1, "not-blob-0"))
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    with pytest.raises(Refused, match="topup_reused"):
        await world.owner().write_off([budget()], replace(topup(1, "blob-0"), blob="another"))


async def test_topup_rerun_idempotent() -> None:
    world = await opened()
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    before = world.docs()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert world.docs() == before


async def test_write_off_refused_while_enabled() -> None:
    world = await opened()
    with pytest.raises(Refused, match="enabled"):
        await world.owner().write_off([budget()], topup(1, "blob-0"))


async def test_generation_recovered_from_chain_and_snapshot() -> None:
    world = await opened()
    await lose_month_and_write_off(world)
    await world.snapshotter().run()
    await lose_month_and_write_off(world, n=2)
    assert month(world).generation == 2


async def test_earlier_generation_outcome_moves_no_counter() -> None:
    world = await opened()
    gate, ticket = await sent(world)
    await lose_month_and_write_off(world)
    before = month(world)
    await gate.settle(ticket, TokenUsage(5))  # within its maximum
    assert month(world) == before
    assert Reservation.from_doc(world.docs()[f"res:{ticket.value}"]).state is ResState.SETTLED


async def test_late_excess_after_write_off_recorded_once_and_disables() -> None:
    world = await opened()
    gate, ticket = await sent(world)
    await lose_month_and_write_off(world)
    await world.snapshotter().run()
    await world.owner().enable("2026-12")
    held = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    await gate.settle(ticket, TokenUsage(100))
    actual = Reservation.from_doc(world.docs()[f"res:{ticket.value}"]).actual_cost or 0
    after = month(world)
    assert after.alloc[Allocation.DEV].late_excess == actual - held.max_cost > 0
    assert (after.enabled, after.disabled_reason) == (False, "overrun")


async def test_late_excess_replay_idempotent() -> None:
    world = await opened()
    gate, ticket = await sent(world)
    await lose_month_and_write_off(world)
    await gate.settle(ticket, TokenUsage(100))
    once = month(world).alloc[Allocation.DEV].late_excess
    await gate.settle(ticket, TokenUsage(100))
    assert month(world).alloc[Allocation.DEV].late_excess == once


async def test_second_write_off_after_late_excess_counts_once() -> None:
    world = await opened()
    gate, ticket = await sent(world)
    await lose_month_and_write_off(world)
    await gate.settle(ticket, TokenUsage(100_000_000))  # an excess larger than any cap
    excess = month(world).alloc[Allocation.DEV].late_excess
    first_written = month(world).alloc[Allocation.DEV].written_off
    await world.snapshotter().run()
    await world.owner().write_off([budget(), topup(1, "blob-0")], topup(2, "blob-1"))
    dev = month(world).alloc[Allocation.DEV]
    # R162: e.g. 100 written off + 7 excess becomes 107 written off and 0 excess.
    assert first_written + excess > ALLOWANCE + 3_000_000
    assert dev.written_off == first_written + excess
    assert dev.late_excess == 0
    assert (await world.snapshotter().run()).status == "OK"


async def test_selftest_keeps_disabled_month_disabled() -> None:
    world = await opened()
    await world.owner().disable()
    report = await world.owner().selftest("2026-12")
    assert report["restored"] == "left disabled"
    assert not month(world).enabled


async def test_selftest_settles_nothing() -> None:
    world = await opened()
    report = await world.owner().selftest("2026-12")
    assert (report["reserve_release"], report["disabled_refuses"]) == ("ok", "ok")
    assert month(world).enabled
    held = [Reservation.from_doc(d) for k, d in world.docs().items() if k.startswith("res:")]
    assert [r.state for r in held] == [ResState.RELEASED]
    assert month(world).alloc[Allocation.DEV].settled == 0


def test_compare_is_pure_and_names_keys_only() -> None:
    verdict = compare({"budgetfile:2026-12:0": {"n": 0}}, "s1", {})
    assert verdict.status == "MISMATCH"
    assert verdict.reasons == ("vanished:budgetfile:2026-12:0",)
