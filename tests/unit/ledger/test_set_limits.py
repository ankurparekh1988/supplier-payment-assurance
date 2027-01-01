"""The owner changes an open month's limits at any time, audited and tamper-evident."""

import pytest

from spa.app.ledger_store import Insert
from spa.app.spend import DirectScope, Refused, spend_scope
from spa.app.spend_owner import LimitChange, NotOwnerError, verify
from spa.app.spend_runs import Claimed, Deferred, Runs
from spa.domain.ledger import Allocation, BudgetError, LimitsRecord, Month, Quota, limits_row
from spa.ledger import _parser, limit_change
from tests.unit.ledger.support import (
    INVESTIGATION,
    OUTBOX,
    TENANT,
    World,
    budget,
    embed,
    opened,
    topup,
)


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


def audits(world: World) -> list[dict[str, object]]:
    return [dict(d) for k, d in world.docs().items() if k.startswith("audit:")]


async def test_raising_runs_per_day_admits_another_run_today() -> None:
    # December's four a day could only change at the next month: now it changes at once.
    world = await opened(file=budget(agent_runs_per_day=1))
    runs = Runs(world.ledger())
    assert isinstance(await runs.claim(TENANT, INVESTIGATION, 1, 0, OUTBOX, 1), Claimed)
    assert await runs.claim(TENANT, INVESTIGATION, 2, 0, OUTBOX, 1) == Deferred("budget")
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=3))
    assert isinstance(await Runs(world.ledger()).claim(TENANT, INVESTIGATION, 2, 0, OUTBOX, 1),
                      Claimed)  # fmt: skip
    assert (month(world).day_agent_max, month(world).enabled) == (3, True)
    assert (await verify(world.ledger())).status == "OK"


async def test_every_limit_changes_and_the_month_still_verifies() -> None:
    world = await opened()
    change = LimitChange(
        runs_per_day=10, cap_total=12_000_000, caps={"dev": 12_000_000},
        direct_purposes={"query_embedding": 60_000}, f0_per_day={"language": 150},
        f0_per_month={"language": 1500},
    )  # fmt: skip
    await world.owner().set_limits("2026-12", change)
    m = month(world)
    assert (m.day_agent_max, m.cap_total, m.alloc[Allocation.DEV].cap) == (
        10,
        12_000_000,
        12_000_000,
    )
    assert (m.direct_purposes["query_embedding"], m.day_f0_max["language"]) == (60_000, 150)
    assert Quota.from_doc(world.docs()["quota:language:2026-12"]).soft_cap == 1500
    assert (await world.snapshotter().run()).status == "OK"
    assert (await verify(world.ledger())).status == "OK"


async def test_each_change_is_audited_with_the_limits_before_and_after() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    [audit] = [a for a in audits(world) if a["action"] == "set_limits"]
    detail = audit["detail"]
    assert isinstance(detail, dict)
    assert (detail["before"]["day_agent_max"], detail["after"]["day_agent_max"]) == (60, 10)
    assert audit["who"] == "owner-oid" and audit["month"] == "2026-12"


async def test_a_limit_edited_outside_the_command_is_still_a_mismatch() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    await world.snapshotter().run()
    world.store.tamper("month:2026-12", day_agent_max=40)
    assert "limits:month:2026-12" in (await verify(world.ledger())).reasons


async def test_a_lost_or_edited_limits_record_is_a_mismatch() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    await world.snapshotter().run()
    [key] = [k for k in world.store.row_keys() if k.startswith("limits:")]
    world.store.tamper(key, limits={"day_agent_max": 40})
    assert f"immutable:{key}" in (await verify(world.ledger())).reasons
    world.store.delete(key)
    assert f"vanished:{key}" in (await verify(world.ledger())).reasons


@pytest.mark.parametrize(
    ("change", "refusal"),
    [
        (LimitChange(runs_per_day=61), "agent_runs_per_day"),
        (LimitChange(caps={"eval": 1}), "inactive"),
        (LimitChange(caps={"nope": 1}), "unknown allocation"),
        (LimitChange(cap_total=0), "positive"),
        (LimitChange(f0_per_day={"translator": 1}), "unknown f0 service"),
        (LimitChange(direct_purposes={"query_embedding": -1}), "negative"),
    ],
)
async def test_an_invalid_change_is_refused_and_changes_nothing(
    change: LimitChange, refusal: str
) -> None:
    world = await opened()
    before = dict(world.docs())
    with pytest.raises(BudgetError, match=refusal):
        await world.owner().set_limits("2026-12", change)
    assert dict(world.docs()) == before


async def test_a_cap_below_what_is_already_used_is_refused() -> None:
    world = await opened()
    for _ in range(2):  # 1 micro-USD each
        async with spend_scope(DirectScope("query_embedding")):
            await world.gate().reserve(embed())
    with pytest.raises(Refused, match="below_used"):
        await world.owner().set_limits("2026-12", LimitChange(caps={"dev": 1}))


async def test_only_the_owner_changes_limits_and_only_on_an_open_month() -> None:
    world = await opened()
    with pytest.raises(NotOwnerError):
        await world.owner(caller="worker-oid").set_limits("2026-12", LimitChange(runs_per_day=9))
    with pytest.raises(Refused, match="no_month"):
        await world.owner().set_limits("2027-01", LimitChange(runs_per_day=9))
    with pytest.raises(BudgetError, match="nothing to change"):
        await world.owner().set_limits("2026-12", LimitChange())


def test_the_command_line_changes_only_the_limits_it_names() -> None:
    args = _parser().parse_args([
        "set-limits", "2026-12", "--runs-per-day", "10", "--cap", "dev=1.50",
        "--cap-total-usd", "1.50", "--f0-per-day", "language=150",
    ])  # fmt: skip
    assert limit_change(args) == LimitChange(
        runs_per_day=10, cap_total=1_500_000, caps={"dev": 1_500_000},
        f0_per_day={"language": 150},
    )  # fmt: skip
    with pytest.raises(BudgetError, match="NAME=VALUE"):
        limit_change(_parser().parse_args(["set-limits", "2026-12", "--cap", "dev"]))
    with pytest.raises(BudgetError, match="micro-USD"):
        limit_change(_parser().parse_args(["set-limits", "2026-12", "--cap", "dev=0.0000001"]))


# --- write-off and tamper evidence --------------------------------------------------------

SMALL = {"dev": "0.000002", "eval": "0", "eval_partial": "0", "di_s0": "0"}


async def test_a_write_off_keeps_a_changed_monthly_record_limit() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(f0_per_month={"language": 1500}))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().disable()
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert Quota.from_doc(world.docs()["quota:language:2026-12"]).soft_cap == 1500
    assert (await verify(world.ledger())).status == "OK"


async def test_a_quota_a_write_off_rebuilt_can_still_be_raised() -> None:
    world = await opened()
    await world.owner().disable()
    world.store.delete("quota:language:2026-12")
    await world.owner().write_off([budget()], topup(1, "blob-0"))
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().set_limits("2026-12", LimitChange(f0_per_month={"language": 2000}))
    quota = Quota.from_doc(world.docs()["quota:language:2026-12"])
    assert (quota.generation, quota.used, quota.soft_cap) == (1, 1000, 2000)
    assert (await verify(world.ledger())).status == "OK"
    world.store.tamper("quota:language:2026-12", used=0, written_off=0)
    assert "limits:quota:language:2026-12" in (await verify(world.ledger())).reasons


async def test_a_write_off_keeps_the_owners_raised_limits_without_an_overrun() -> None:
    world = await opened(file=budget(cap_total_usd="0.000002", allocations_usd=SMALL))
    change = LimitChange(runs_per_day=10, cap_total=4, caps={"dev": 4})
    await world.owner().set_limits("2026-12", change)
    for _ in range(4):  # 1 micro-USD each: twice the file's cap, within the owner's
        async with spend_scope(DirectScope("query_embedding")):
            await world.gate().reserve(embed())
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().disable()
    file = budget(cap_total_usd="0.000002", allocations_usd=SMALL)
    await world.owner().write_off([file], topup(1, "blob-0", dev="0.000001"))
    after = month(world)
    assert after.overrun_price_version is None
    assert (after.alloc[Allocation.DEV].cap, after.cap_total, after.day_agent_max) == (5, 5, 10)
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")  # no overrun to clear: the spend was approved


async def test_a_limits_record_needs_its_owner_audit_and_an_unbroken_sequence() -> None:
    world = await opened()
    await world.owner().set_limits("2026-12", LimitChange(runs_per_day=10))
    [audit] = [k for k, d in world.docs().items() if d.get("action") == "set_limits"]
    world.store.delete(audit)
    assert "limits_audit:limits:2026-12:000001" in (await verify(world.ledger())).reasons

    world = await opened()
    forged = dict(world.docs()["budgetfile:2026-12:0"]["limits"])
    forged["day_agent_max"] = 40  # a limits row inserted beside a matching month edit
    record = LimitsRecord("2026-12", 0, 999_999, forged, "2026-12-18T12:00:00+00:00")
    await world.store.transact([Insert(limits_row("2026-12", 999_999), record.to_doc())])
    world.store.tamper("month:2026-12", day_agent_max=40)
    reasons = (await verify(world.ledger())).reasons
    assert {"limits_gap:month:2026-12", "limits_audit:limits:2026-12:999999"} <= set(reasons)
