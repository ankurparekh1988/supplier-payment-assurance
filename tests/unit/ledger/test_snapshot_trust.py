"""The snapshot baseline is trusted only with intact history; a mismatch stop needs proof."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from spa import ledger as cli
from spa.app.ledger_store import Snapshot
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import Snapshotter, verify
from spa.domain.ledger import Month
from tests.unit.ledger.support import OWNER, World, embed, opened


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


async def spend(world: World) -> None:
    async with spend_scope(DirectScope("query_embedding")):
        await world.gate().reserve(embed())


async def test_deleted_history_is_never_a_new_root() -> None:
    world = await opened()
    await spend(world)
    world.snaps.snapshots.clear()
    verdict = await world.snapshotter().run()
    assert (verdict.status, verdict.reasons) == ("MISMATCH", ("history:missing",))
    assert world.snaps.snapshots == []  # nothing was appended as a fresh root
    assert (await verify(world.ledger())).status == "MISMATCH"
    assert month(world).enabled is False


@pytest.mark.parametrize("lost", [0, 1], ids=["root", "intermediate"])
async def test_missing_root_or_intermediate_history_is_a_mismatch(lost: int) -> None:
    world = await opened()
    for _ in range(2):
        await spend(world)
        assert (await world.snapshotter().run()).status == "OK"
    del world.snaps.snapshots[lost]
    verdict = await world.snapshotter().run()
    assert verdict.status == "MISMATCH"
    assert "history:gap" in verdict.reasons


async def test_a_latest_that_does_not_follow_from_its_predecessor_is_a_mismatch() -> None:
    world = await opened()
    await spend(world)
    await world.snapshotter().run()
    latest = world.snaps.snapshots[-1]
    forged = {k: v for k, v in latest.entities.items() if not k.startswith("res:")}
    world.snaps.snapshots[-1] = Snapshot(latest.id, latest.taken_at, latest.predecessor, forged)
    verdict = await world.snapshotter().run()
    assert "history:invalid" in verdict.reasons


async def test_the_ok_from_before_a_mismatch_never_clears_the_stop() -> None:
    world = await opened()
    world.store.tamper("month:2026-12", day_agent_max=999)
    assert (await verify(world.ledger())).status == "MISMATCH"
    assert month(world).disabled_reason == "snapshot_mismatch"
    with pytest.raises(Refused, match="compare_mismatch"):
        await world.owner().enable("2026-12")  # a fresh owner instance
    world.store.tamper("month:2026-12", day_agent_max=60)  # repaired
    with pytest.raises(Refused, match="health_snapshot_older"):
        await world.owner().enable("2026-12")  # the pre-failure OK can't clear it
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")
    assert (month(world).enabled, month(world).day_agent_max) == (True, 60)


async def test_competing_appends_never_fork_the_chain() -> None:
    world = await opened()
    await spend(world)
    arrived: list[str] = []
    both = asyncio.Event()
    append = world.snaps.append

    async def meet(snapshot: Snapshot) -> None:
        arrived.append(snapshot.id)
        if len(arrived) == 2:
            both.set()
        await both.wait()
        await append(snapshot)

    world.snaps.append = meet  # type: ignore[method-assign]
    first, second = Snapshotter(world.store, world.snaps, clock=world.clock), world.snapshotter()
    verdicts = await asyncio.gather(first.run(), second.run())
    assert sorted(v.status for v in verdicts) == ["OK", "UNCERTAIN"]
    assert arrived[0] == arrived[1]  # both tried to extend the same predecessor
    ids = [s.id for s in world.snaps.snapshots]
    assert ids == sorted(set(ids)) and len(ids) == 2
    health = await world.snaps.health()
    assert health is not None and (health.status, health.snapshot_id) == ("OK", ids[-1])


async def test_listing_failure_replaces_an_older_ok_with_uncertain() -> None:
    world = await opened()
    world.snaps.list_unavailable = True
    verdict = await world.snapshotter().run()
    assert verdict.status == "UNCERTAIN"
    health = world.snaps.current_health
    assert health is not None and health.status == "UNCERTAIN"


def _cli(world: World, monkeypatch: pytest.MonkeyPatch) -> None:
    @asynccontextmanager
    async def stores(settings: Any) -> AsyncIterator[tuple[Any, Any, str]]:
        yield world.store, world.snaps, OWNER

    settings = SimpleNamespace(configured=True, owner_object_id=OWNER)
    monkeypatch.setattr(cli, "ledger_stores", stores)
    monkeypatch.setattr(cli, "LedgerSettings", lambda: settings)


async def test_cli_exits_non_zero_when_a_check_is_not_ok(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    world = await opened()
    _cli(world, monkeypatch)
    assert await asyncio.to_thread(cli.main, ["snapshot"]) == 0
    world.store.tamper("month:2026-12", day_agent_max=999)
    assert await asyncio.to_thread(cli.main, ["snapshot"]) == 1
    assert await asyncio.to_thread(cli.main, ["reconcile"]) == 1
    assert "MISMATCH" in capsys.readouterr().out
