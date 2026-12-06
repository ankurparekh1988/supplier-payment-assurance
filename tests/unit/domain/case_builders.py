"""Builders for SPA-10 case domain tests: payments, flags, runs and revision content."""

from datetime import date
from decimal import Decimal
from uuid import UUID, uuid4

from spa.domain import cases
from spa.domain import duplicates as dup
from spa.domain.cases import FlagIn, GapTarget, PaymentIn, RunIn

LEEDS = dup.POLICIES["leeds-spending"]
POLICIES = {"leeds-spending": LEEDS}
SOURCE = "leeds-spending"
SEPT = date(2026, 9, 1)
TENANT = UUID("00000000-0000-4000-8000-0000000000aa")
SUP = UUID("00000000-0000-4000-8000-0000000000a1")
SUP2 = UUID("00000000-0000-4000-8000-0000000000b1")
_rec = iter(range(1, 10**9))


def manifest_of(period: date) -> UUID:
    return UUID(int=period.toordinal())


def pay(day: date, amount: str = "1000.00", supplier: UUID = SUP, period: date = SEPT) -> PaymentIn:
    row = dup.Row(
        uuid4(), manifest_of(period), period, next(_rec), day, Decimal(amount), None, "E", supplier
    )
    return PaymentIn(SOURCE, row)


def flag(
    a: PaymentIn,
    b: PaymentIn,
    rule: dup.Rule = dup.Rule.SAME_SUPPLIER_WINDOW,
    status: dup.Reversal = dup.Reversal.NONE,
    credit: UUID | None = None,
    run: UUID | None = None,
    **attrs: object,
) -> FlagIn:
    base: dict[str, object] = dict(
        gap_boundary=False, unaligned=False, severity=dup.Severity.LOW,
        reference_relation="LINE_ID", expense_relation="EQUAL",
    )  # fmt: skip
    base.update(attrs)
    return FlagIn(
        run_id=run or UUID(int=b.row.period.toordinal() + 7),
        pair_key=dup.pair_key(rule, a.row.id, b.row.id),
        rule=rule,
        earlier=a.row.id,
        later=b.row.id,
        amount=b.row.amount,
        disposition="SUPPRESSED_REVERSAL" if status is dup.Reversal.MATCHED else "CANDIDATE",
        reversal_status=status,
        credit=credit,
        day_gap=(b.row.date - a.row.date).days,
        **base,  # type: ignore[arg-type]
    )


def full_slots(period: date = SEPT, missing: tuple[date, ...] = ()) -> tuple[dup.Slot, ...]:
    return tuple(
        dup.Slot(m, dup.SlotState.ABSENT)
        if m in missing
        else dup.Slot(m, dup.SlotState.CURRENT_RESOLVED, manifest_of(m), "name-norm/1", "f")
        for m in dup.scope(LEEDS, period)
    )


def run_in(
    period: date = SEPT,
    reversals: dict[UUID, tuple[dup.Reversal, UUID | None]] | None = None,
    missing: tuple[date, ...] = (),
) -> RunIn:
    return RunIn(
        UUID(int=period.toordinal() + 7), SOURCE, period, manifest_of(period),
        full_slots(period, missing), reversals or {},
    )  # fmt: skip


def content(
    flags: list[FlagIn],
    payments: list[PaymentIn],
    runs: list[RunIn] | None = None,
    gaps: tuple[GapTarget, ...] = (),
) -> cases.RevisionContent:
    by_id = {p.row.id: p for p in payments}
    statuses = cases.member_statuses(
        by_id, {r.manifest_id: r for r in (runs if runs is not None else [run_in()])}, POLICIES
    )
    [component] = [c for c in cases.components(flags, by_id) if c.has_candidate]
    return cases.revision_content(component, by_id, statuses, gaps, POLICIES, TENANT)
