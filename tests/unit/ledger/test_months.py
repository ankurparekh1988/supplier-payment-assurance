"""Months and owner control: open guards, enable conditions, kill switch, close, billing."""

import pytest

import spa.app.spend
import spa.app.spend_owner
from spa.app.ai import TokenUsage
from spa.app.ledger_store import Insert
from spa.app.prices import PRICE_VERSION
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import NotOwnerError
from spa.domain.ledger import Allocation, BudgetError, Month, MonthState, Reservation, ResState
from spa.testing.ledger_memory import MemoryLedgerStore
from tests.unit.ledger.support import BUDGET, OWNER, World, budget, chat, embed, opened, running


async def test_open_month_writes_marker_month_and_quotas_disabled() -> None:
    world = World()
    await world.owner().open_month(budget())
    keys = world.store.row_keys()
    assert "budgetfile:2026-12:0" in keys
    assert {"quota:language:2026-12", "quota:content_safety:2026-12"} <= set(keys)
    month = Month.from_doc(world.docs()["month:2026-12"])
    assert month.state is MonthState.OPEN
    assert not month.enabled
    assert month.alloc[Allocation.DEV].cap == 10_000_000
    assert month.cap_total == 10_000_000


async def test_open_health_enable_then_dev_reservation_with_inactive_zero() -> None:
    world = await opened()
    month = Month.from_doc(world.docs()["month:2026-12"])
    assert month.enabled
    assert all(month.alloc[a].cap == 0 for a in (Allocation.EVAL, Allocation.DI_S0))
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await world.gate().reserve(embed())
    assert ticket.value


@pytest.mark.parametrize(
    "trace",
    ["budgetfile:2026-12:0", "res:x", "devrun:x", "quota:language:2026-12", "audit:x", "snapshot"],
)
async def test_open_refused_when_any_trace_exists(trace: str) -> None:
    world = World()
    if trace == "snapshot":
        await world.owner().open_month(budget())
        await world.snapshotter().run()
        world.store = MemoryLedgerStore()  # the table is lost, the snapshot isn't
    else:
        doc: dict[str, object] = {"month": "2026-12", "action": "open_month"}
        if trace.startswith("budgetfile"):
            doc = {"month": "2026-12", "n": 0}
        await world.store.transact([Insert(trace, doc)])
    with pytest.raises(Refused, match="trace"):
        await world.owner().open_month(budget())


async def test_open_fills_only_kill_switch_placeholder_and_keeps_it_disabled() -> None:
    world = World()
    world.clock.now = world.clock.now.replace(month=11, day=30)
    await world.owner().disable()  # writes a placeholder for December
    world.clock.now = world.clock.now.replace(month=12, day=1)
    await world.owner().open_month(budget())
    month = Month.from_doc(world.docs()["month:2026-12"])
    assert month.state is MonthState.OPEN
    assert not month.enabled
    assert month.disabled_reason == "kill_switch"


async def test_open_refuses_past_and_far_months() -> None:
    world = World()
    with pytest.raises(Refused, match="month"):
        await world.owner().open_month(budget(month="2026-11"))
    with pytest.raises(Refused, match="month"):
        await world.owner().open_month(budget(month="2027-02"))


async def test_missing_month_row_refuses_reserve() -> None:
    world = await opened()
    world.store.delete("month:2026-12")
    with pytest.raises(Refused, match="no_month"):
        async with spend_scope(DirectScope("query_embedding")):
            await world.ledger().reserve(embed())


async def test_missing_quota_row_refuses() -> None:
    world = await opened()
    world.store.delete("quota:language:2026-12")
    from tests.unit.ledger.support import safety

    with pytest.raises(Refused, match="quota_missing"):
        async with spend_scope(DirectScope("query_embedding")):
            await world.ledger().reserve(safety())


async def test_disable_current_and_next_with_placeholder() -> None:
    world = await opened()
    report = await world.owner().disable()
    docs = world.docs()
    assert not Month.from_doc(docs["month:2026-12"]).enabled
    placeholder = Month.from_doc(docs["month:2027-01"])
    assert (placeholder.state, placeholder.enabled) == (MonthState.PENDING_OPEN, False)
    assert report == {"sent": 0, "unknown": 0}


async def test_kill_switch_race() -> None:
    world = await opened()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await world.gate().reserve(embed())
        await world.owner().disable()
        assert await world.gate().mark_sent(ticket) is False


async def test_enable_requires_fresh_ok_snapshot_with_generation() -> None:
    world = World()
    await world.owner().open_month(budget())
    with pytest.raises(Refused, match="health"):
        await world.owner().enable("2026-12")
    await world.snapshotter().run()
    world.clock.advance(hours=49)
    with pytest.raises(Refused, match="health_stale"):
        await world.owner().enable("2026-12")


async def test_enable_refused_when_dev_or_total_exhausted() -> None:
    allocations = {**BUDGET["allocations_usd"], "dev": "0.000002"}
    world = await opened(file=budget(cap_total_usd="0.000002", allocations_usd=allocations))
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await world.gate().reserve(embed())  # 1 micro-USD
        assert await world.gate().mark_sent(ticket) is False  # another gate: never live
    async with spend_scope(DirectScope("query_embedding")):
        await world.gate().reserve(embed())  # fills dev and total
    await world.owner().disable()
    await world.snapshotter().run()
    with pytest.raises(Refused, match="exhausted"):
        await world.owner().enable("2026-12")


async def test_enable_after_overrun_needs_new_price_version() -> None:
    world = await opened()
    doc = dict(world.docs()["month:2026-12"])
    world.store.tamper(
        "month:2026-12",
        enabled=False,
        disabled_reason="overrun",
        overrun_price_version=PRICE_VERSION,
    )
    await world.snapshotter().run()
    with pytest.raises(Refused, match="overrun"):
        await world.owner().enable("2026-12")
    assert doc["price_version"] == PRICE_VERSION


async def test_a_budget_at_the_old_price_table_opens_nothing() -> None:
    world = World()
    with pytest.raises(BudgetError, match="current price table"):
        await world.owner().open_month(budget(price_version="v1"))
    assert world.store.row_keys() == []


async def _opened_at_v1(monkeypatch: pytest.MonkeyPatch) -> World:
    """A month opened while v1 was current, as before this price change."""
    monkeypatch.setattr(spa.app.spend_owner, "PRICE_VERSION", "v1")
    monkeypatch.setattr(spa.app.spend, "PRICE_VERSION", "v1")
    world = await opened(file=budget(price_version="v1"))
    monkeypatch.undo()
    return world


async def test_a_month_at_v1_refuses_new_reservations(monkeypatch: pytest.MonkeyPatch) -> None:
    world = await _opened_at_v1(monkeypatch)
    with pytest.raises(Refused, match="price_version"):
        async with spend_scope(DirectScope("query_embedding")):
            await world.ledger().reserve(embed())


async def test_a_v1_reservation_still_settles_at_v1(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(spa.app.spend_owner, "PRICE_VERSION", "v1")
    monkeypatch.setattr(spa.app.spend, "PRICE_VERSION", "v1")
    world = await opened(file=budget(price_version="v1"))
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
        monkeypatch.undo()  # v2 becomes current with the reservation in flight
        await gate.settle(ticket, TokenUsage(1_000, 0))
    (res,) = [Reservation.from_doc(d) for k, d in world.docs().items() if k.startswith("res:")]
    # 1,000 x 0.484, not 750 at v2.
    assert (res.state, res.price_version, res.actual_cost) == (ResState.SETTLED, "v1", 484)


async def test_an_overrun_at_v1_reprices_then_reenables_at_v2(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await _opened_at_v1(monkeypatch)
    world.store.tamper(
        "month:2026-12", enabled=False, disabled_reason="overrun", overrun_price_version="v1"
    )
    await world.snapshotter().run()
    with pytest.raises(Refused, match="price_version"):
        await world.owner().enable("2026-12")  # enable never switches the version
    await world.owner().reprice("2026-12")
    await world.snapshotter().run()
    await world.owner().enable("2026-12")
    doc = world.docs()["month:2026-12"]
    assert (doc["enabled"], doc["price_version"], doc["overrun_price_version"]) == (
        True,
        "v2",
        None,
    )


async def test_budget_input_rejects_nonzero_inactive_cap() -> None:
    with pytest.raises(BudgetError, match="inactive"):
        budget(allocations_usd={**BUDGET["allocations_usd"], "eval": "1.00"})


async def test_record_billing_never_changes_state() -> None:
    world = await opened()
    before = world.docs()["month:2026-12"]
    await world.owner().record_billing("2026-12", 1_234_567)
    assert world.docs()["month:2026-12"] == before
    assert any(k.startswith("audit:") for k in world.docs())


async def test_close_month_archives_unknown() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
        await gate.unknown(ticket)
    with pytest.raises(Refused, match="month_not_ended"):
        await world.owner().close_month("2026-12")
    world.clock.now = world.clock.now.replace(year=2027, month=1, day=1)
    await world.owner().close_month("2026-12")
    docs = world.docs()
    assert docs[f"res:{ticket.value}"]["state"] == ResState.ARCHIVED_LIABILITY
    month = Month.from_doc(docs["month:2026-12"])
    assert month.state is MonthState.CLOSED
    assert month.alloc[Allocation.DEV].unknown > 0  # still counted


async def test_owner_commands_refuse_non_owner() -> None:
    world = await opened()
    with pytest.raises(NotOwnerError):
        await world.owner(caller="worker-oid").disable()
    assert OWNER == "owner-oid"
