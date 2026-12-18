"""Contract 11 domain rules: rounding, transitions, admission, outcomes, days, run identity."""

from datetime import UTC, datetime
from decimal import Decimal
from uuid import UUID

import pytest

from spa.domain.ledger import (
    INACTIVE,
    Allocation,
    BudgetError,
    Counters,
    Month,
    MonthState,
    ResState,
    Run,
    RunState,
    admission_problem,
    in_blackout,
    month_key,
    reachable,
    run_id,
    to_micro,
    validate_caps,
)

T1, T2 = UUID(int=1), UUID(int=2)
INV = UUID(int=10)


def month(**dev: int) -> Month:
    m = Month.empty("2026-12")
    m.state = MonthState.OPEN
    m.enabled = True
    m.cap_total = 10_000
    m.alloc[Allocation.DEV] = Counters(
        cap=dev.get("cap", 10_000), **{k: v for k, v in dev.items() if k != "cap"}
    )
    m.day = "2026-12-18"
    m.day_agent_max = 60
    return m


def test_rounding_is_always_up() -> None:
    assert to_micro(Decimal("0.0000001")) == 1
    assert to_micro(Decimal("2")) == 2
    assert to_micro(Decimal("2.000001")) == 3


def test_transition_graph() -> None:
    assert reachable(ResState.RESERVED, ResState.SETTLED)
    assert reachable(ResState.UNKNOWN, ResState.SETTLED)
    assert not reachable(ResState.SENT, ResState.RELEASED)
    assert not reachable(ResState.SETTLED, ResState.UNKNOWN)
    assert reachable(ResState.SENT, ResState.SENT)


def test_admission_checks_every_cap() -> None:
    m = month(cap=100, direct_open=101)
    assert admission_problem(m, None, None, None) == "allocation"
    m = month(cap=100, direct_open=50)
    m.cap_total = 40
    assert admission_problem(m, None, None, None) == "total"
    m = month()
    run = Run.claimed(T1, INV, 1, 0, UUID(int=5), 1, budget=10, now=datetime.now(UTC))
    run.open = 11
    assert admission_problem(m, run, None, None) == "run_budget"
    run.open, run.calls = 0, 9
    assert admission_problem(m, run, None, None) == "run_calls"
    m.day_agent_runs = 61
    assert admission_problem(m, None, None, None) == "day_runs"


def test_outcome_never_refused_and_overrun_disables() -> None:
    m = month(cap=100, settled=150)
    assert m.over_cap()
    m.disable_for_overrun("v1")
    assert not m.enabled
    assert m.disabled_reason == "overrun"
    assert m.overrun_price_version == "v1"


def test_non_dev_allocations_are_refused() -> None:
    m = month()
    for allocation in INACTIVE:
        m.alloc[allocation] = Counters(cap=500)
        assert admission_problem(m, None, None, None, allocation=allocation) == "inactive"


def test_budget_input_rejects_nonzero_inactive_cap() -> None:
    with pytest.raises(BudgetError, match="inactive"):
        validate_caps({"dev": 10, "eval": 1}, cap_total=10)
    validate_caps({"dev": 10, "eval": 0, "eval_partial": 0, "di_s0": 0}, cap_total=10)


def test_enable_needs_positive_total_and_dev_headroom_only() -> None:
    m = month(cap=100)
    for allocation in INACTIVE:
        m.alloc[allocation] = Counters()
    assert m.enable_problem() is None
    m.alloc[Allocation.DEV].settled = 100
    assert m.enable_problem() == "dev_exhausted"
    m = month(cap=100)
    m.cap_total = 0
    assert m.enable_problem() == "total_exhausted"


def test_blackout_last_ten_minutes_utc() -> None:
    assert in_blackout(datetime(2026, 12, 31, 23, 50, 0, tzinfo=UTC))
    assert not in_blackout(datetime(2026, 12, 31, 23, 49, 59, tzinfo=UTC))
    assert month_key(datetime(2026, 12, 31, 23, 59, tzinfo=UTC)) == "2026-12"


def test_run_id_is_tenant_qualified() -> None:
    assert run_id(T1, INV, 1, 0) != run_id(T2, INV, 1, 0)
    assert run_id(T1, INV, 1, 0) == run_id(T1, INV, 1, 0)
    assert run_id(T1, INV, 1, 0) != run_id(T1, INV, 1, 1)


def test_day_bucket_rollover() -> None:
    m = month()
    m.day_agent_runs = 5
    m.day_f0["language"] = 7
    m.roll_day("2026-12-19")
    assert (m.day, m.day_agent_runs, m.day_f0) == ("2026-12-19", 0, {})
    m.roll_day("2026-12-19")
    assert m.day == "2026-12-19"


def test_documents_round_trip() -> None:
    m = month(cap=7, unknown=3)
    m.direct_purposes = {"query_embedding": 500}
    assert Month.from_doc(m.to_doc()) == m
    run = Run.claimed(T1, INV, 2, 1, UUID(int=9), 4, budget=40, now=datetime.now(UTC))
    assert Run.from_doc(run.to_doc()) == run
    assert run.state is RunState.CLAIMED
