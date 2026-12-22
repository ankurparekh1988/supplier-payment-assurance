"""Write-off needs the whole applied history, and refuses evidence it can't rank (design §6.6)."""

from dataclasses import replace
from typing import Any

import pytest

from spa.app.spend import Refused
from spa.domain.ledger import Month
from spa.domain.ledger_compare import compare
from tests.unit.ledger.support import World, budget, opened, topup


def unchanged(world: World) -> dict[str, dict[str, Any]]:
    """Every row as plain dicts: generation, month, quotas, markers and audits included."""
    return {k: dict(v) for k, v in world.docs().items()}


async def written_off_twice() -> World:
    world = await opened()
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    await world.owner().write_off([budget(), topup(1, "blob-0")], topup(2, "blob-1"))
    return world


async def test_an_empty_store_cannot_be_written_off() -> None:
    world = World()
    with pytest.raises(Refused, match="chain"):
        await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert unchanged(world) == {}


async def test_a_never_opened_placeholder_stays_unspendable() -> None:
    world = World()
    await world.owner().disable()
    before = unchanged(world)
    assert Month.from_doc(before["month:2026-12"]).price_version == ""
    with pytest.raises(Refused, match="chain"):
        await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert unchanged(world) == before


@pytest.mark.parametrize("lost", ["budgetfile:2026-12:0", "budgetfile:2026-12:1"])
async def test_a_missing_applied_marker_refuses_and_changes_nothing(lost: str) -> None:
    world = await opened()
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    world.store.delete(lost)
    before = unchanged(world)
    with pytest.raises(Refused, match="chain"):
        await world.owner().write_off([budget(), topup(1, "blob-0")], topup(2, "blob-1"))
    assert unchanged(world) == before


async def test_a_marker_beyond_the_new_top_up_refuses() -> None:
    world = await written_off_twice()
    world.store.delete("budgetfile:2026-12:1")
    before = unchanged(world)
    with pytest.raises(Refused, match="chain"):
        await world.owner().write_off([budget()], topup(1, "blob-0", dev="4.00"))
    assert unchanged(world) == before


async def test_a_marker_gap_is_a_comparison_mismatch() -> None:
    world = await written_off_twice()
    assert "marker_gap:month:2026-12" not in compare(None, None, world.docs()).reasons
    world.store.delete("budgetfile:2026-12:1")
    assert "marker_gap:month:2026-12" in compare(None, None, world.docs()).reasons


async def test_a_lost_month_with_its_markers_recovers_and_replays() -> None:
    world = await opened()
    world.store.delete("month:2026-12")
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    recovered = unchanged(world)
    assert Month.from_doc(recovered["month:2026-12"]).generation == 1
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert unchanged(world) == recovered


async def test_an_unknown_current_overrun_refuses_and_changes_nothing() -> None:
    world = await opened()
    await world.owner().disable()
    world.store.tamper("month:2026-12", overrun_price_version="v9")
    before = unchanged(world)
    with pytest.raises(Refused, match="price_unknown"):
        await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert unchanged(world) == before


async def test_an_unknown_snapshot_overrun_refuses_and_changes_nothing() -> None:
    world = await opened()
    await world.owner().disable()
    assert (await world.snapshotter().run()).status == "OK"
    latest = world.snaps.snapshots[-1]
    entities = {**latest.entities}
    entities["month:2026-12"] = {**entities["month:2026-12"], "overrun_price_version": "v9"}
    world.snaps.snapshots[-1] = replace(latest, entities=entities)
    world.store.delete("month:2026-12")
    before = unchanged(world)
    with pytest.raises(Refused, match="price_unknown"):
        await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert unchanged(world) == before
