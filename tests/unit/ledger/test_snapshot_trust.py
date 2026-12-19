"""The snapshot baseline is trusted only with intact history; a mismatch stop needs proof."""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from types import SimpleNamespace
from typing import Any

import pytest

from spa import ledger as cli
from spa.app.ai import GateRefusedError, TokenUsage
from spa.app.ledger_store import Snapshot
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import Snapshotter, verify
from spa.app.spend_runs import Deferred, Runs
from spa.domain.ledger import Month
from tests.unit.ledger.support import (
    INVESTIGATION,
    OUTBOX,
    OWNER,
    TENANT,
    World,
    budget,
    embed,
    opened,
)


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


@pytest.mark.parametrize("order", ["mismatch_then_owner_stop", "owner_stop_then_mismatch"])
async def test_a_mismatch_stop_outlives_a_later_reason_change(order: str) -> None:
    world = await opened()
    if order == "owner_stop_then_mismatch":
        await world.owner().disable()
    world.store.tamper("month:2026-12", day_agent_max=999)
    assert (await verify(world.ledger())).status == "MISMATCH"
    world.store.tamper("month:2026-12", day_agent_max=60)  # repaired
    if order == "mismatch_then_owner_stop":
        await world.owner().disable()
    assert month(world).disabled_reason == (
        "kill_switch" if order == "mismatch_then_owner_stop" else "snapshot_mismatch"
    )
    with pytest.raises(Refused, match="health_snapshot_older"):
        await world.owner().enable("2026-12")  # the pre-failure OK still can't clear it
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")  # a snapshot since the stop: valid recovery
    assert month(world).enabled


async def _settled_then_snapshotted(world: World) -> None:
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(5))
    assert (await world.snapshotter().run()).status == "OK"  # snapshot 1


@pytest.mark.parametrize("rolled_back", [False, True])
async def test_a_lost_latest_snapshot_is_never_blessed_by_rerunning(rolled_back: bool) -> None:
    world = await opened()
    await _settled_then_snapshotted(world)
    world.snaps.snapshots.pop()  # lose snapshot 1
    if rolled_back:  # the settlement and its counter go too, as of snapshot 0
        (key,) = [k for k in world.docs() if k.startswith("res:")]
        world.store.delete(key)
        doc = world.docs()["month:2026-12"]
        world.store.tamper(
            "month:2026-12", alloc={**doc["alloc"], "dev": {**doc["alloc"]["dev"], "settled": 0}}
        )
    world.snaps.list_unavailable = True
    assert (await world.snapshotter().run()).status == "UNCERTAIN"
    world.snaps.list_unavailable = False
    for _ in range(3):
        verdict = await world.snapshotter().run()
        assert verdict.status == "MISMATCH" and "history:missing" in verdict.reasons
    assert [s.id for s in world.snaps.snapshots] == ["0000000000"]
    health = world.snaps.current_health
    assert health is not None and (health.status, health.tip) == ("MISMATCH", "0000000001")
    with pytest.raises(Refused):
        async with spend_scope(DirectScope("query_embedding")):
            await world.ledger().reserve(embed())


async def test_a_snapshot_chains_only_from_the_snapshot_it_checked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from spa.app import spend_owner

    world = await opened()
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
    checked, resume = asyncio.Event(), asyncio.Event()
    original = spend_owner.check_against

    async def held(*args: Any, **kwargs: Any) -> Any:
        result = await original(*args, **kwargs)
        if not checked.is_set():  # snapshot A pauses right after its check
            checked.set()
            await resume.wait()
        return result

    monkeypatch.setattr(spend_owner, "check_against", held)
    a = asyncio.create_task(world.snapshotter().run())
    await checked.wait()
    await gate.settle(ticket, TokenUsage(5))
    assert (await world.snapshotter().run()).status == "OK"  # B publishes the SETTLED state
    resume.set()
    assert (await a).status == "UNCERTAIN"  # A's older scan never extends B's snapshot
    assert [s.predecessor for s in world.snaps.snapshots] == [None, "0000000000"]
    assert (await verify(world.ledger())).status == "OK"  # the next writer check is clean
    assert (await world.snapshotter().run()).status == "OK"


def _hold_first_publication(world: World) -> tuple[asyncio.Event, asyncio.Event]:
    """Pause the first conditional health publication (after its snapshot is appended)."""
    held, resume = asyncio.Event(), asyncio.Event()
    publish_if = world.snaps.publish_if

    async def paused(health: Any, version: Any) -> None:
        if not held.is_set():
            held.set()
            await resume.wait()
        await publish_if(health, version)

    world.snaps.publish_if = paused  # type: ignore[method-assign]
    return held, resume


async def test_a_delayed_ok_never_erases_a_newer_stop() -> None:
    world = await opened()
    gate = world.gate()
    ledger = world.ledger()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        held, resume = _hold_first_publication(world)
        a = asyncio.create_task(world.snapshotter().run())
        await held.wait()  # A appended snapshot 1 and is about to publish OK
        world.store.tamper("month:2026-12", day_agent_max=999)
        assert (await world.snapshotter().run()).status == "MISMATCH"  # B
        assert await ledger.health_problem(month(world)) == "health_mismatch"
        resume.set()
        assert (await a).status == "UNCERTAIN"  # A is stale: it publishes nothing
        health = world.snaps.current_health
        assert health is not None and health.status == "MISMATCH"
        assert await gate.mark_sent(ticket) is False
    assert (await world.snapshotter().run()).status == "MISMATCH"  # the next scan too


async def test_a_delayed_ok_never_lowers_the_tip() -> None:
    world = await opened()
    await spend(world)
    held, resume = _hold_first_publication(world)
    a = asyncio.create_task(world.snapshotter().run())
    await held.wait()  # A appended snapshot 1
    assert (await world.snapshotter().run()).status == "OK"  # B appends and publishes 2
    resume.set()
    assert (await a).status == "UNCERTAIN"
    health = world.snaps.current_health
    assert health is not None and (health.tip, health.snapshot_id) == ("0000000002",) * 2
    world.snaps.snapshots.pop()  # lose snapshot 2 only
    assert (await verify(world.ledger())).status == "MISMATCH"
    with pytest.raises(Refused):
        async with spend_scope(DirectScope("query_embedding")):
            await world.ledger().reserve(embed())
    assert (await world.snapshotter().run()).status == "MISMATCH"
    assert [s.id for s in world.snaps.snapshots] == ["0000000000", "0000000001"]


@pytest.mark.parametrize("failures", [1, 3], ids=["one_failed_read", "unreadable"])
async def test_a_transient_health_read_never_destroys_the_tip(failures: int) -> None:
    world = await opened()
    world.snaps.health_read_failures = failures
    verdict = await world.snapshotter().run()
    assert verdict.status == ("OK" if failures == 1 else "UNCERTAIN")
    health = world.snaps.current_health
    assert health is not None and health.tip is not None  # the trusted position is kept
    assert (await world.snapshotter().run()).status == "OK"  # a fresh checked OK
    assert (await verify(world.ledger())).status == "OK"
    assert month(world).enabled


async def test_an_interrupted_first_publication_is_safely_retried() -> None:
    world = World()
    await world.owner().open_month(budget())
    world.snaps.publish_failures = 1  # the root is created, its OK publication fails
    assert (await world.snapshotter().run()).status == "UNCERTAIN"
    assert [s.id for s in world.snaps.snapshots] == ["0000000000"]
    assert (await world.snapshotter().run()).status == "OK"  # nothing relied on health yet
    await world.owner().enable("2026-12")
    await spend(world)


def _pause_publications(world: World, n: int) -> list[tuple[asyncio.Event, asyncio.Event]]:
    """Pause each of the first ``n`` conditional publications until released."""
    gates = [(asyncio.Event(), asyncio.Event()) for _ in range(n)]
    publish_if = world.snaps.publish_if
    calls = iter(gates)

    async def paused(health: Any, version: Any) -> None:
        if (gate := next(calls, None)) is not None:
            gate[0].set()
            await gate[1].wait()
        await publish_if(health, version)

    world.snaps.publish_if = paused  # type: ignore[method-assign]
    return gates


async def _refused_everywhere(world: World, gate: Any, ticket: Any) -> None:
    """Dispatch, a new reservation and a run claim are all refused."""
    assert await gate.mark_sent(ticket) is False
    with pytest.raises(GateRefusedError):
        await gate.reserve(embed())
    claim = await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1)
    assert claim == Deferred("disabled")


@pytest.mark.parametrize("order", ["ok_first", "stop_first"])
async def test_a_stop_that_loses_the_publication_race_is_never_discarded(order: str) -> None:
    world = await opened()
    gate = world.gate()
    limit = world.docs()["month:2026-12"]["day_agent_max"]
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        (a_held, a_go), (b_held, b_go) = _pause_publications(world, 2)
        a = asyncio.create_task(world.snapshotter().run())
        await a_held.wait()  # A appended snapshot 1 and holds an OK for version h1
        world.store.tamper("month:2026-12", day_agent_max=999)
        b = asyncio.create_task(world.snapshotter().run())
        await b_held.wait()  # B holds a MISMATCH for the same version
        for go, task in ((a_go, a), (b_go, b)) if order == "ok_first" else ((b_go, b), (a_go, a)):
            go.set()
            await task
        health = world.snaps.current_health
        assert health is not None and health.status == "MISMATCH"
        assert health.tip is not None  # the trusted position survives either order
        await _refused_everywhere(world, gate, ticket)
        assert (await world.snapshotter().run()).status == "MISMATCH"
        world.store.tamper("month:2026-12", day_agent_max=limit)  # repaired
        assert (await world.snapshotter().run()).status == "OK"  # healthy recovery
        assert await gate.mark_sent(await gate.reserve(embed()))  # a refused ticket stays dead


async def test_an_unpublished_failure_refuses_admission_until_a_checked_ok() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        world.snaps.health_read_failures = 3
        verdict = await world.snapshotter().run()
        assert (verdict.status, verdict.reasons) == ("UNCERTAIN", ("health_unreadable",))
        health = world.snaps.current_health  # storage is readable again
        assert health is not None and health.status == "OK" and health.tip is not None
        await _refused_everywhere(world, gate, ticket)  # before any successful check
        assert (await world.snapshotter().run()).status == "OK"
        assert await gate.mark_sent(await gate.reserve(embed()))


async def test_a_stop_that_cannot_be_written_still_refuses_admission() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DirectScope("query_embedding")):
        ticket = await gate.reserve(embed())
        world.store.tamper("month:2026-12", day_agent_max=999)
        world.snaps.publish_failures = 2  # the stop and any fallback write both fail
        await world.snapshotter().run()
        world.snaps.publish_failures = 0
        health = world.snaps.current_health
        assert health is not None and health.status == "OK"  # never replaced blindly
        await _refused_everywhere(world, gate, ticket)
    assert (await world.snapshotter().run()).status == "MISMATCH"
    health = world.snaps.current_health
    assert health is not None and health.status == "MISMATCH"
