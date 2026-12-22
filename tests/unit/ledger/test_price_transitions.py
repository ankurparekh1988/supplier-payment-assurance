"""Price-version transitions: forward-only reprice, enable, recovery after loss (P1-P17)."""

from datetime import UTC, datetime
from typing import Any

import pytest

import spa.app.spend
import spa.app.spend_owner
from spa.app.ai import TokenUsage
from spa.app.ledger_store import Insert
from spa.app.prices import PRICES
from spa.app.spend import DirectScope, Refused, audit_insert, spend_scope
from spa.app.spend_owner import NotOwnerError
from spa.app.spend_runs import Claimed, Runs
from spa.domain.ledger import PRICE_ORDER, BudgetError, Month, Reservation, ResState
from tests.unit.ledger.support import (
    INVESTIGATION,
    OUTBOX_2,
    TENANT,
    World,
    budget,
    embed,
    opened,
    topup,
)

DIRECT = DirectScope("query_embedding")
OVER = TokenUsage(100, 0)
"""Far above the 5 bytes ``embed()`` counts: an estimator overrun."""


def build(monkeypatch: pytest.MonkeyPatch, version: str) -> None:
    """Run the owner commands and the gate as a build whose current table is ``version``."""
    monkeypatch.setattr(spa.app.spend_owner, "PRICE_VERSION", version)
    monkeypatch.setattr(spa.app.spend, "PRICE_VERSION", version)


def month(world: World, key: str = "2026-12") -> Month:
    return Month.from_doc(world.docs()[f"month:{key}"])


async def at_v1(monkeypatch: pytest.MonkeyPatch) -> World:
    build(monkeypatch, "v1")
    return await opened(file=budget(price_version="v1"))


async def sent(world: World, gate: Any) -> Any:
    ticket = await gate.reserve(embed())
    assert await gate.mark_sent(ticket)
    return ticket


async def snapshot_ok(world: World) -> None:
    verdict = await world.snapshotter().run()
    assert verdict.status == "OK", verdict.reasons


def audits(world: World, action: str) -> list[dict[str, Any]]:
    return [
        dict(d) for k, d in world.docs().items() if k.startswith("audit:") and d["action"] == action
    ]


# P1: a late older overrun never replaces a newer, unresolved one.
async def test_a_late_older_overrun_never_clears_a_newer_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    gate = world.gate()
    async with spend_scope(DIRECT):
        a, b = await sent(world, gate), await sent(world, gate)
        await gate.unknown(b)
        await gate.settle(a, OVER)  # overrun at v1 stops the month
        build(monkeypatch, "v2")
        await world.owner().reprice("2026-12")
        await snapshot_ok(world)
        await world.owner().enable("2026-12")
        await gate.settle(await sent(world, gate), OVER)  # overrun at v2
        with pytest.raises(Refused, match="overrun_uncorrected"):
            await world.owner().enable("2026-12")
        await gate.settle(b, OVER)  # the late v1 overrun
    assert month(world).overrun_price_version == "v2"
    await snapshot_ok(world)
    with pytest.raises(Refused, match="overrun_uncorrected"):
        await world.owner().enable("2026-12")
    with pytest.raises(Refused, match="disabled"):
        async with spend_scope(DIRECT):
            await world.ledger().reserve(embed())


# P2: recovery after an overrun, through selftest, stops, close and the next month.
async def test_recovery_after_an_overrun_survives_later_switches(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    gate = world.gate()
    async with spend_scope(DIRECT):
        await gate.settle(await sent(world, gate), OVER)
    build(monkeypatch, "v2")
    with pytest.raises(Refused, match="price_version"):
        await world.owner().enable("2026-12")  # enable never switches the version
    await world.owner().reprice("2026-12")
    await snapshot_ok(world)
    await world.owner().enable("2026-12")
    assert (month(world).price_version, month(world).overrun_price_version) == ("v2", None)
    report = await world.owner().selftest("2026-12")
    assert (report["restored"], report["compare"], report["result"]) == ("enabled", "OK", "ok")
    await world.owner().disable()
    await snapshot_ok(world)
    await world.owner().enable("2026-12")
    await world.owner().disable()
    world.clock.now = datetime(2027, 1, 1, 0, 30, tzinfo=UTC)
    await world.owner().close_month("2026-12")
    await world.owner().open_month(budget(month="2027-01"))
    await snapshot_ok(world)
    await world.owner().enable("2027-01")
    assert month(world, "2027-01").enabled


# P3: calibration without an overrun.
async def test_a_new_table_without_an_overrun_needs_reprice(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    await world.owner().disable()
    build(monkeypatch, "v2")
    with pytest.raises(Refused, match="price_version"):
        await world.owner().enable("2026-12")
    await world.owner().reprice("2026-12")
    [audit] = audits(world, "reprice")
    assert (audit["detail"]["from"], audit["detail"]["to"]) == ("v1", "v2")
    await snapshot_ok(world)
    await world.owner().enable("2026-12")
    assert (await world.owner().selftest("2026-12"))["result"] == "ok"
    async with spend_scope(DIRECT):
        assert await world.ledger().reserve(embed())


# P4: no downgrade, by an older build or by an unaudited edit.
async def test_an_older_build_cannot_move_a_month_back(monkeypatch: pytest.MonkeyPatch) -> None:
    world = await opened()
    await world.owner().disable()
    build(monkeypatch, "v1")
    with pytest.raises(Refused, match="price_version"):
        await world.owner().enable("2026-12")
    with pytest.raises(Refused, match="not_forward"):
        await world.owner().reprice("2026-12")
    assert month(world).price_version == "v2"
    await snapshot_ok(world)
    # What a pre-fix owner build's enable could write: v1, with an enable audit.
    seq = month(world).switch_seq + 1
    world.store.tamper("month:2026-12", price_version="v1", switch_seq=seq)
    await world.store.transact(
        [audit_insert(world.clock(), "owner-oid", "enable", "2026-12", price_version="v1", seq=seq)]
    )
    verdict = await world.snapshotter().run()
    assert verdict.status == "MISMATCH"
    assert "price_downgrade:month:2026-12" in verdict.reasons


# P5: historical files stay readable; stale openings stay refused.
async def test_an_old_opening_file_parses_but_never_opens() -> None:
    assert budget(price_version="v1").price_version == "v1"
    with pytest.raises(BudgetError, match="unknown price_version"):
        budget(price_version="v9")
    world = World()
    with pytest.raises(BudgetError, match="current price table"):
        await world.owner().open_month(budget(price_version="v1"))
    assert "month:2026-12" not in world.docs()


async def test_write_off_over_a_v1_chain_keeps_the_repriced_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    await world.owner().disable()
    build(monkeypatch, "v2")
    await world.owner().reprice("2026-12")
    await snapshot_ok(world)
    world.store.delete("month:2026-12")
    await world.owner().write_off([budget(price_version="v1")], topup(1, "blob-0"))
    assert month(world).price_version == "v2"


# P6: outstanding outcomes keep their own rate; a stale reservation can't be sent.
async def test_outcomes_keep_their_version_and_stale_dispatch_refuses(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    gate = world.gate()
    async with spend_scope(DIRECT):
        in_flight = await sent(world, gate)
        stale = await gate.reserve(embed())
        await world.owner().disable()
        build(monkeypatch, "v2")
        await world.owner().reprice("2026-12")
        await snapshot_ok(world)
        await world.owner().enable("2026-12")
        await gate.settle(in_flight, TokenUsage(5, 0))
        # The month moved to v2 under it: the dispatch's version check refuses.
        assert not await gate.mark_sent(stale)
    settled = Reservation.from_doc(world.docs()[f"res:{in_flight.value}"])
    assert (settled.state, settled.price_version) == (ResState.SETTLED, "v1")
    unsent = Reservation.from_doc(world.docs()[f"res:{stale.value}"])
    assert (unsent.state, unsent.price_version) == (ResState.RESERVED, "v1")


# P7: reprice guards.
async def test_reprice_refuses_enabled_open_runs_backwards_and_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    build(monkeypatch, "v2")
    with pytest.raises(Refused, match="enabled"):
        await world.owner().reprice("2026-12")
    build(monkeypatch, "v1")
    claimed = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX_2, 1)
    assert isinstance(claimed, Claimed)
    await world.owner().disable()
    build(monkeypatch, "v2")
    with pytest.raises(Refused, match="runs_open"):
        await world.owner().reprice("2026-12")
    with pytest.raises(NotOwnerError):
        await world.owner(caller="someone-else").reprice("2026-12")
    build(monkeypatch, "v1")
    with pytest.raises(Refused, match="not_forward"):
        await world.owner().reprice("2026-12")
    assert month(world).price_version == "v1"


# P8: a late older overrun with no newer one stops once and can be lifted.
async def test_a_late_older_overrun_stops_once_and_enable_lifts_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    gate = world.gate()
    async with spend_scope(DIRECT):
        a, b = await sent(world, gate), await sent(world, gate)
        await gate.unknown(a)
        await gate.unknown(b)
        await world.owner().disable()
        build(monkeypatch, "v2")
        await world.owner().reprice("2026-12")
        await snapshot_ok(world)
        await world.owner().enable("2026-12")
        await gate.settle(a, OVER)
        stopped = month(world)
        await gate.settle(b, OVER)
    assert (stopped.enabled, stopped.disabled_reason, stopped.overrun_price_version) == (
        False,
        "overrun",
        "v1",
    )
    assert month(world).switch_seq == stopped.switch_seq  # no second switch
    await snapshot_ok(world)
    await world.owner().enable("2026-12")
    assert (month(world).enabled, month(world).overrun_price_version) == (True, None)


async def _repriced_to_v2(monkeypatch: pytest.MonkeyPatch, *, snapshot: bool = True) -> World:
    world = await at_v1(monkeypatch)
    await world.owner().disable()
    build(monkeypatch, "v2")
    await world.owner().reprice("2026-12")
    if snapshot:
        await snapshot_ok(world)
    return world


# P9: loss of the month row.
async def test_loss_recovers_the_repriced_version(monkeypatch: pytest.MonkeyPatch) -> None:
    world = await _repriced_to_v2(monkeypatch)
    world.store.delete("month:2026-12")
    await world.owner().write_off([budget(price_version="v1")], topup(1, "blob-0"))
    assert month(world).price_version == "v2"


# P10: loss followed by the kill switch's unpriced placeholder.
async def test_loss_then_placeholder_recovers_the_repriced_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _repriced_to_v2(monkeypatch)
    world.store.delete("month:2026-12")
    await world.owner().disable()
    assert month(world).price_version == ""
    await world.owner().write_off([budget(price_version="v1")], topup(1, "blob-0"))
    assert month(world).price_version == "v2"


# P11: audits lost as well; the snapshot alone proves the price, or nothing above the marker.
# Recovery rebuilds the price and keeps the month off; it never restores lost audits, so
# their loss stays a comparison mismatch and the month can't be enabled on this evidence.
@pytest.mark.parametrize(("snapshot", "expected"), [(True, "v2"), (False, "v1")])
async def test_loss_with_audits_gone_uses_the_snapshot(
    monkeypatch: pytest.MonkeyPatch, snapshot: bool, expected: str
) -> None:
    world = await _repriced_to_v2(monkeypatch, snapshot=snapshot)
    world.store.delete("month:2026-12")
    lost = [k for k in world.docs() if k.startswith("audit:")]
    for key in lost:
        world.store.delete(key)
    await world.owner().write_off([budget(price_version="v1")], topup(1, "blob-0"))
    assert (month(world).price_version, month(world).enabled) == (expected, False)
    verdict = await world.snapshotter().run()
    assert verdict.status == "MISMATCH"
    assert any(reason.startswith("vanished:audit:") for reason in verdict.reasons)


# P12: contradictions refuse and change nothing.
@pytest.mark.parametrize(("version", "reason"), [("v2", "price_unproven"), ("v9", "price_unknown")])
async def test_write_off_refuses_an_unprovable_price(
    monkeypatch: pytest.MonkeyPatch, version: str, reason: str
) -> None:
    world = await at_v1(monkeypatch)
    await world.owner().disable()
    build(monkeypatch, "v2")
    world.store.tamper("month:2026-12", price_version=version)
    before = dict(world.docs()["month:2026-12"])
    with pytest.raises(Refused, match=reason):
        await world.owner().write_off([budget(price_version="v1")], topup(1, "blob-0"))
    assert dict(world.docs()["month:2026-12"]) == before
    assert "budgetfile:2026-12:1" not in world.docs()


# P13: the overrun floor from entities alone, and a target equal to an overrun.
async def test_the_overrun_floor_survives_loss_from_entities_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await at_v1(monkeypatch)
    gate = world.gate()
    async with spend_scope(DIRECT):
        await gate.settle(await sent(world, gate), OVER)  # the snapshot predates it
    world.store.delete("month:2026-12")
    await world.owner().write_off([budget(price_version="v1")], topup(1, "blob-0"))
    assert month(world).overrun_price_version == "v1"
    world.store.tamper("month:2026-12", overrun_price_version="v2")
    build(monkeypatch, "v2")
    with pytest.raises(Refused, match="overrun_uncorrected"):
        await world.owner().reprice("2026-12")


# P14: unpriced placeholders are never ranked.
async def test_repeated_placeholders_snapshot_ok_and_january_opens() -> None:
    world = await opened()
    await world.owner().disable()
    assert month(world, "2027-01").price_version == ""
    await snapshot_ok(world)
    await world.owner().disable()
    await snapshot_ok(world)
    await world.owner().open_month(budget(month="2027-01"))
    await snapshot_ok(world)
    await world.owner().enable("2027-01")


# P15: no enable before a snapshot holds the new version, whatever the clock.
async def test_enable_waits_for_a_snapshot_holding_the_new_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _repriced_to_v2(monkeypatch, snapshot=False)  # the clock never moved
    with pytest.raises(Refused, match="health_snapshot_older"):
        await world.owner().enable("2026-12")
    await snapshot_ok(world)
    await world.owner().enable("2026-12")
    await world.owner().disable()
    await world.owner().enable("2026-12")
    assert month(world).enabled


# P16: a priced row must name a known version, from its first observation.
async def test_an_unknown_price_version_is_a_mismatch() -> None:
    world = await opened()
    doc = {**world.docs()["month:2026-12"], "key": "2027-01", "price_version": "v9"}
    await world.store.transact([Insert("month:2027-01", doc)])
    verdict = await world.snapshotter().run()
    assert "price_unknown:month:2027-01" in verdict.reasons


# P17: the domain's order is the published table's.
def test_domain_price_order_matches_the_published_table() -> None:
    assert tuple(PRICES) == PRICE_ORDER
