"""Owner limit changes stay accounted for through write-offs, audits and retries."""

from collections.abc import Callable, Mapping, Sequence
from typing import Any

import pytest

from spa.app.ai import TextRecords
from spa.app.ledger_store import Insert, Versioned
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import LimitChange, verify
from spa.app.spend_runs import Claimed, Runs
from spa.domain.ledger import Allocation, Month, Quota
from tests.unit.ledger.support import (
    INVESTIGATION,
    OUTBOX,
    TENANT,
    World,
    budget,
    opened,
    safety,
    topup,
)

DIRECT = DirectScope("query_embedding")
RECORD = "limits:2026-12:000001"
USD = 1_000_000


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


def quota(world: World, service: str = "language") -> Quota:
    return Quota.from_doc(world.docs()[f"quota:{service}:2026-12"])


def audit_key(world: World) -> str:
    [key] = [k for k, d in world.docs().items() if d.get("action") == "set_limits"]
    return key


async def reasons(world: World) -> tuple[str, ...]:
    return (await verify(world.ledger())).reasons


async def use_records(world: World, records: int, *, settle: bool = True) -> None:
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(records))
        if settle:
            assert await gate.mark_sent(ticket)
            await gate.settle(ticket, TextRecords(records))


async def rebuilt() -> World:
    """December with its language quota lost and rebuilt by a write-off."""
    world = await opened()
    await world.owner().disable()
    world.store.delete("quota:language:2026-12")
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert (await world.snapshotter().run()).status == "OK"
    return world


# --- rebuilt quotas -----------------------------------------------------------------------


async def test_a_raised_rebuilt_quota_still_counts_its_written_off_records() -> None:
    world = await rebuilt()
    await world.owner().set_limits("2026-12", LimitChange(f0_per_month={"language": 1010}))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")
    world.clock.advance(days=1)
    await use_records(world, 10)
    assert quota(world).used == 1010
    assert await reasons(world) == ()
    world.store.tamper("quota:language:2026-12", used=1000)
    assert "quota_records:language:2026-12" in await reasons(world)


async def test_a_kept_quota_cannot_be_passed_off_as_rebuilt() -> None:
    world = await opened()
    await use_records(world, 10)  # after the last snapshot
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert (quota(world).generation, quota(world).used) == (0, 10)  # kept, not rebuilt
    world.store.tamper("quota:language:2026-12", generation=1, used=0, written_off=0)
    assert "limits:quota:language:2026-12" in await reasons(world)


async def test_rows_rebuilt_before_the_written_off_count_existed_still_compare() -> None:
    world = await opened()
    await world.owner().disable()
    world.store.delete("quota:language:2026-12")
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    rows = world.store._rows  # an older ledger: neither row names the new fields
    del rows["quota:language:2026-12"][0]["written_off"]
    for limits in rows["budgetfile:2026-12:1"][0]["limits"]["quotas"].values():
        del limits["written_off"], limits["generation"]
    assert quota(world).written_off == quota(world).soft_cap == 1000
    assert (await world.snapshotter().run()).status == "OK"
    world.store.tamper("quota:language:2026-12", used=999)
    assert "quota_generation:language:2026-12" in await reasons(world)


# --- repeated write-offs ------------------------------------------------------------------


async def test_approved_limits_carry_through_repeated_write_offs() -> None:
    world = await opened()
    change = LimitChange(runs_per_day=10, cap_total=14 * USD, caps={"dev": 14 * USD})
    await world.owner().set_limits("2026-12", change)
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().write_off([budget(), topup(1, "blob-0")], topup(2, "blob-1"))
    assert (await world.snapshotter().run()).status == "OK"
    m = month(world)
    dev = m.alloc[Allocation.DEV]
    assert (dev.cap, m.cap_total, dev.written_off) == (20 * USD, 20 * USD, 17 * USD)
    assert (m.day_agent_max, m.overrun_price_version) == (10, None)
    await world.owner().enable("2026-12")


# --- audits and sequence ------------------------------------------------------------------


def _who(doc: Mapping[str, Any]) -> dict[str, Any]:
    return {"who": "worker-oid"}


def _no_before(doc: Mapping[str, Any]) -> dict[str, Any]:
    return {"detail": {k: v for k, v in doc["detail"].items() if k != "before"}}


def _wrong_before(doc: Mapping[str, Any]) -> dict[str, Any]:
    before = {**doc["detail"]["before"], "day_agent_max": 7}
    return {"detail": {**doc["detail"], "before": before}}


@pytest.mark.parametrize("edit", [_who, _no_before, _wrong_before])
async def test_an_audit_that_does_not_record_the_owners_change_is_a_mismatch(
    edit: Callable[[Mapping[str, Any]], dict[str, Any]],
) -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    key = audit_key(world)
    world.store.tamper(key, **edit(world.docs()[key]))
    assert f"limits_audit:{RECORD}" in await reasons(world)


async def test_a_second_audit_for_the_same_change_is_a_mismatch() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    copy = dict(world.docs()[audit_key(world)])
    await world.store.transact([Insert("audit:2026-12-18T12:00:00+00:00:copy", copy)])
    assert f"limits_audit:{RECORD}" in await reasons(world)


async def test_a_lost_limits_record_stays_a_mismatch_through_a_write_off() -> None:
    world = await opened()
    await world.owner().disable()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    world.store.delete(RECORD)  # before any snapshot held it; its audit remains
    assert f"limits_audit:{RECORD}" in await reasons(world)
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert f"limits_audit:{RECORD}" in await reasons(world)  # a write-off never covers it
    assert (await world.snapshotter().run()).status == "MISMATCH"
    with pytest.raises(Refused, match="compare_mismatch"):
        await world.owner().set_limits("2026-12", LimitChange(f0_per_month={"language": 1500}))
    assert not [k for k in world.store.row_keys() if k.startswith("limits:")]


async def test_changes_with_their_records_intact_continue_in_sequence() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=12))
    assert [k for k in world.store.row_keys() if k.startswith("limits:")] == [
        "limits:2026-12:000001",
        "limits:2026-12:000002",
    ]
    assert await reasons(world) == ()


async def test_a_copied_limits_record_is_a_duplicate_sequence() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    copy = dict(world.docs()[RECORD])  # sequence 1 again, under the next key
    await world.store.transact([Insert("limits:2026-12:000002", copy)])
    assert "limits_gap:month:2026-12" in await reasons(world)
    with pytest.raises(Refused, match="compare_mismatch"):
        await world.owner().set_limits("2026-12", LimitChange(runs_per_day=12))


# --- commitments --------------------------------------------------------------------------


async def test_runs_per_day_cannot_go_below_the_runs_claimed_today() -> None:
    world = await opened()
    assert isinstance(
        await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1), Claimed
    )
    before = dict(world.docs())
    with pytest.raises(Refused, match="below_used"):
        await world.owner().set_limits("2026-12", LimitChange(runs_per_day=0))
    assert dict(world.docs()) == before
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=1))
    world.clock.advance(days=1)  # yesterday's claim no longer counts against today
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=0))
    assert month(world).day_agent_max == 0


async def test_daily_records_cannot_go_below_the_records_reserved_today() -> None:
    world = await opened()
    await use_records(world, 5, settle=False)
    before = dict(world.docs())
    with pytest.raises(Refused, match="below_used"):
        await world.owner().set_limits("2026-12", LimitChange(f0_per_day={"language": 4}))
    assert dict(world.docs()) == before
    await world.owner().set_limits("2026-12", LimitChange(f0_per_day={"language": 5}))


async def test_monthly_records_cannot_go_below_the_records_held_for_evaluation() -> None:
    world = await opened()
    before = dict(world.docs())
    with pytest.raises(Refused, match="below_used"):
        change = LimitChange(f0_per_month={"content_safety": 199})
        await world.owner().set_limits("2026-12", change)
    assert dict(world.docs()) == before
    await world.owner().set_limits("2026-12", LimitChange(f0_per_month={"content_safety": 200}))
    assert quota(world, "content_safety").soft_cap == 200


# --- retries ------------------------------------------------------------------------------


async def test_a_change_retried_after_a_conflict_is_compared_again() -> None:
    world = await opened(file=budget(agent_runs_per_day=4))

    def edit(ops: object) -> None:
        world.store.tamper("month:2026-12", day_agent_max=60)

    world.store.before_transact = edit
    with pytest.raises(Refused, match="compare_mismatch"):
        await world.owner().set_limits("2026-12", LimitChange(f0_per_day={"language": 150}))
    assert not [k for k in world.store.row_keys() if k.startswith("limits:")]
    assert "limits:month:2026-12" in await reasons(world)


async def test_a_legitimate_concurrent_write_is_retried() -> None:
    world = await opened()

    def touch(ops: object) -> None:
        world.store.tamper("month:2026-12", changed_at="2026-12-18T12:00:01+00:00")

    world.store.before_transact = touch
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    assert month(world).day_agent_max == 10
    assert await reasons(world) == ()


async def test_a_quota_edited_around_the_comparison_is_refused_without_owner_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world = await opened()
    await use_records(world, 10)
    assert await reasons(world) == ()
    real_get = world.store.get
    edited: list[bool] = []

    async def get(keys: Sequence[str]) -> dict[str, Versioned]:
        if "quota:language:2026-12" in keys and not edited:
            edited.append(True)  # the edit lands as the command reads the quota
            world.store.tamper("quota:language:2026-12", used=0)
        return await real_get(keys)

    monkeypatch.setattr(world.store, "get", get)
    with pytest.raises(Refused, match="compare_mismatch"):
        await world.owner().set_limits("2026-12", LimitChange(f0_per_month={"language": 5}))
    assert edited
    assert not [k for k in world.store.row_keys() if k.startswith("limits:")]
    assert not [d for d in world.docs().values() if d.get("action") == "set_limits"]
    assert quota(world).soft_cap == 1000


async def test_a_quota_edited_just_before_the_write_is_compared_again() -> None:
    world = await opened()
    await use_records(world, 10)

    def edit(ops: object) -> None:
        world.store.tamper("quota:language:2026-12", used=0)

    world.store.before_transact = edit
    with pytest.raises(Refused, match="compare_mismatch"):
        await world.owner().set_limits("2026-12", LimitChange(f0_per_month={"language": 20}))
    assert not [k for k in world.store.row_keys() if k.startswith("limits:")]
