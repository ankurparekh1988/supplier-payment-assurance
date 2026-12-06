"""SPA-10 case domain: exposure arithmetic, grouping, statuses, digests (pure, no database)."""

import random
from datetime import date, timedelta
from decimal import Decimal, localcontext
from uuid import UUID, uuid4

import pytest

from spa.domain import cases
from spa.domain import duplicates as dup
from spa.domain.cases import (
    CaseInvariantError,
    Exposure,
    ExposureError,
    Family,
    FlagIn,
    GapTarget,
    IncompleteReason,
    MemberReversal,
    MemberStatus,
    PaymentIn,
    ReversalSource,
    RunIn,
)
from spa.domain.money import Money
from tests.unit.domain import case_oracle

MAX_MONEY = Money("999999999999.99")


def test_exposure_can_exceed_the_money_bound_exactly() -> None:
    assert Exposure.of(MAX_MONEY).times(2) == Exposure("1999999999999.98")
    assert str(Exposure.of(MAX_MONEY).times(2)) == "1999999999999.98"


def test_exposure_allows_a_negative_credited_line() -> None:
    line = Exposure.zero() - Exposure.of(Money("5.00"))
    assert line == Exposure("-5.00") and str(line) == "-5.00"


@pytest.mark.parametrize(
    "bad", [1.0, True, "NaN", "Infinity", "-Infinity", 10**17, "-100000000000000000", "0.001"]
)
def test_exposure_refuses_floats_non_finite_out_of_range_and_sub_penny(bad: object) -> None:
    with pytest.raises(ExposureError):
        Exposure(bad)  # type: ignore[arg-type]


def test_exposure_overflow_from_arithmetic_is_refused() -> None:
    big = Exposure("99999999999999999.99")
    with pytest.raises(ExposureError):
        big + Exposure("0.01")
    with pytest.raises(ExposureError):
        Exposure.of(MAX_MONEY).times(200_000)


def test_exposure_ignores_the_ambient_decimal_context() -> None:
    expected = Exposure.of(MAX_MONEY).times(3) - Exposure("0.07")
    with localcontext() as ctx:
        ctx.prec = 5
        got = Exposure.of(MAX_MONEY).times(3) - Exposure("0.07")
    assert got == expected
    assert got.amount == Decimal("2999999999999.90")


# --- Grouping, member statuses, credits and revision content (Task 2) ---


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


def test_components_equal_the_brute_force_oracle() -> None:
    rng = random.Random(10)  # noqa: S311 - seeded test data, not security
    for _ in range(300):
        people = [pay(SEPT + timedelta(days=i), supplier=rng.choice([SUP, SUP2])) for i in range(9)]
        by_id = {p.row.id: p for p in people}
        flags = []
        for _ in range(rng.randint(1, 10)):
            a, b = sorted(rng.sample(people, 2), key=lambda p: p.row.order)
            rule = rng.choice(list(dup.Rule))
            status = rng.choice([dup.Reversal.NONE, dup.Reversal.MATCHED])
            flags.append(
                flag(a, b, rule, status, uuid4() if status is dup.Reversal.MATCHED else None)
            )
        got = {(c.family, c.members) for c in cases.components(flags, by_id)}
        assert got == case_oracle.components(flags)


def test_a_component_with_two_amounts_is_an_invariant_failure() -> None:
    a, b = pay(SEPT + timedelta(days=1)), pay(SEPT + timedelta(days=2), "999.00")
    with pytest.raises(CaseInvariantError, match="MIXED_AMOUNT"):
        cases.components([flag(a, b)], {a.row.id: a, b.row.id: b})


def test_a_suppressed_pair_connects_members_but_never_creates_a_case() -> None:
    a, b, c = (pay(SEPT + timedelta(days=d)) for d in (2, 5, 8))
    credit = uuid4()
    ab = flag(a, b, status=dup.Reversal.MATCHED, credit=credit)
    bc = flag(b, c)
    runs = [run_in(reversals={b.row.id: (dup.Reversal.MATCHED, credit)})]
    rev = content([ab, bc], [a, b, c], runs)
    assert (rev.n, rev.m, rev.anchor) == (3, 1, a.row.id)
    assert rev.exposure == Exposure("1000.00")
    only = cases.components([ab], {a.row.id: a, b.row.id: b})
    assert [x.has_candidate for x in only] == [False]


def test_member_status_sources() -> None:
    covered, contested, gap_member = (pay(SEPT + timedelta(days=d)) for d in (2, 5, 8))
    late = pay(date(2026, 10, 3), period=date(2026, 10, 1))
    runs = {manifest_of(SEPT): run_in(reversals={contested.row.id: (dup.Reversal.CONTESTED, None)})}
    by_id = {p.row.id: p for p in (covered, contested, late)}
    got = cases.member_statuses(by_id, runs, POLICIES)
    assert got[covered.row.id] == MemberStatus(
        MemberReversal.NONE, ReversalSource.DERIVED, runs[manifest_of(SEPT)].run_id, None
    )
    assert got[contested.row.id].status is MemberReversal.CONTESTED
    assert got[contested.row.id].source is ReversalSource.ROW
    assert got[late.row.id] == MemberStatus(
        MemberReversal.UNKNOWN, ReversalSource.NO_RUN, None, None
    )
    gappy = {manifest_of(SEPT): run_in(missing=(date(2026, 10, 1),))}
    derived = cases.member_statuses({gap_member.row.id: gap_member}, gappy, POLICIES)
    assert derived[gap_member.row.id].status is MemberReversal.INCOMPLETE


def test_an_earliest_member_contested_only_in_its_own_run_makes_the_case_incomplete() -> None:
    a, b = pay(SEPT + timedelta(days=2)), pay(SEPT + timedelta(days=6))
    runs = [run_in(reversals={a.row.id: (dup.Reversal.CONTESTED, None)})]
    rev = content([flag(a, b)], [a, b], runs)
    assert rev.reasons == frozenset({IncompleteReason.CREDIT_UNRESOLVED})
    assert rev.exposure == Exposure("1000.00")


def test_a_matched_original_cancels_one_copy_and_its_line_is_negative() -> None:
    a, b, c = (pay(SEPT + timedelta(days=d)) for d in (2, 5, 8))
    credit = uuid4()
    runs = [run_in(reversals={a.row.id: (dup.Reversal.MATCHED, credit)})]
    rev = content([flag(a, b), flag(b, c)], [a, b, c], runs)
    assert rev.exposure == Exposure("1000.00")  # (3 - 2) copies
    original = next(line for line in rev.lines if line.payment_id == a.row.id)
    assert (original.role, original.contribution) == ("ORIGINAL", Exposure("-1000.00"))
    assert sum((ln.contribution for ln in rev.lines), Exposure.zero()) == rev.exposure


def test_one_credit_owned_by_two_payments_is_refused() -> None:
    a, b = pay(SEPT + timedelta(days=2)), pay(SEPT + timedelta(days=6))
    credit = uuid4()
    statuses = {
        a.row.id: MemberStatus(MemberReversal.MATCHED, ReversalSource.ROW, uuid4(), credit),
    }
    cases.verify_credits(statuses, {credit: {a.row.id}})
    with pytest.raises(CaseInvariantError, match="CREDIT_CONFLICT"):
        cases.verify_credits(statuses, {credit: {a.row.id, b.row.id}})


def test_a_flag_status_must_equal_its_later_members_status() -> None:
    a, b = pay(SEPT + timedelta(days=2)), pay(SEPT + timedelta(days=6))
    by_id = {a.row.id: a, b.row.id: b}
    statuses = cases.member_statuses(by_id, {manifest_of(SEPT): run_in()}, POLICIES)
    cases.check_flag_statuses([flag(a, b)], statuses)
    with pytest.raises(CaseInvariantError, match="FLAG_STATUS"):
        cases.check_flag_statuses([flag(a, b, status=dup.Reversal.INCOMPLETE)], statuses)


def test_incomplete_reasons() -> None:
    a, b = pay(SEPT + timedelta(days=2)), pay(SEPT + timedelta(days=6))
    edge = content([flag(a, b, gap_boundary=True)], [a, b])
    assert edge.reasons == frozenset({IncompleteReason.SCOPE_EDGE})
    gap = content([flag(a, b)], [a, b], gaps=(GapTarget(SOURCE, date(2026, 11, 1), "PENDING"),))
    assert IncompleteReason.GAP_TARGET in gap.reasons
    untargeted = content([flag(a, b)], [a, b], runs=[])
    assert IncompleteReason.MEMBER_UNTARGETED in untargeted.reasons


def test_the_digest_ignores_run_ids_and_covers_material_evidence() -> None:
    a, b = pay(SEPT + timedelta(days=2)), pay(SEPT + timedelta(days=6))
    base = content([flag(a, b)], [a, b]).digest
    assert content([flag(a, b, run=uuid4())], [a, b]).digest == base
    assert content([flag(a, b, severity=dup.Severity.MEDIUM)], [a, b]).digest != base
    contested = [run_in(reversals={a.row.id: (dup.Reversal.CONTESTED, None)})]
    assert content([flag(a, b)], [a, b], contested).digest != base
    gap = (GapTarget(SOURCE, date(2026, 11, 1), "PENDING"),)
    assert content([flag(a, b)], [a, b], gaps=gap).digest != base


def test_grouping_is_independent_of_input_order() -> None:
    people = [pay(SEPT + timedelta(days=d)) for d in (2, 5, 8, 11)]
    flags = [flag(people[i], people[i + 1]) for i in range(3)]
    one = content(flags, people)
    two = content(list(reversed(flags)), list(reversed(people)))
    assert (one.grouping_key, one.digest, one.lines) == (two.grouping_key, two.digest, two.lines)
    assert one.family is Family.SAME_SUPPLIER
