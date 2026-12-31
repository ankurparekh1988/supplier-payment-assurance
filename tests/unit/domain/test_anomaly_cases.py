"""Anomaly cases: one per flagged payment, case exposure and the per-month lifecycle."""

from dataclasses import replace
from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest

from spa.domain import anomalies as anom
from spa.domain import anomaly_cases as ac
from spa.domain import duplicates as dup
from tests.unit.domain.anomaly_builders import SEP, S, evaluate, fact, history, row

K = anom.Kind
R = dup.Reversal
SOURCE = "leeds-spending"
TENANT = UUID("00000000-0000-0000-0000-0000000000f1")
CREDIT_A = UUID("00000000-0000-0000-0000-0000000000a1")
CREDIT_B = UUID("00000000-0000-0000-0000-0000000000a2")
DISSOLVED = fact(dissolved=date(2026, 9, 1), status="dissolved")
HISTORY_DAYS = (date(2026, 7, 1), date(2026, 7, 20), date(2026, 8, 10), date(2026, 8, 25))


def dissolved_payment(amount: str = "2000.00") -> tuple[anom.Evaluation, dup.Row]:
    target = row(date(2026, 9, 2), amount)
    return evaluate([target], companies={S: DISSOLVED}), target


def content(
    evaluation: anom.Evaluation,
    payment: dup.Row,
    reversal: tuple[dup.Reversal, UUID | None] = (R.NONE, None),
    companies: dict[UUID, anom.CompanyEvidence] | None = None,
) -> ac.CaseContent:
    found = ac.contents(
        evaluation,
        {payment.id: reversal},
        {S: DISSOLVED} if companies is None else companies,
        source=SOURCE,
    )
    return found[payment.id]


def test_one_case_per_payment_whatever_its_flags() -> None:
    # Dissolved and unusual in amount: one case, at the higher severity.
    target = row(date(2026, 9, 20), "6000.00")
    rows = [*history("100.00", *HISTORY_DAYS), target]
    evaluation = evaluate(rows, companies={S: DISSOLVED})
    found = ac.contents(evaluation, {target.id: (R.NONE, None)}, {S: DISSOLVED}, source=SOURCE)
    assert list(found) == [target.id]
    case = found[target.id]
    assert case.kinds == (K.POST_DISSOLUTION, K.UNUSUAL_AMOUNT)
    assert case.severity is dup.Severity.HIGH
    assert (case.source, case.period, case.amount) == (SOURCE, SEP, Decimal("6000.00"))


def test_case_keys_differ_by_payment_and_tenant() -> None:
    payment = UUID("00000000-0000-0000-0000-0000000000e1")
    other = UUID("00000000-0000-0000-0000-0000000000e2")
    assert ac.case_key(TENANT, payment) == ac.case_key(TENANT, payment)
    assert ac.case_key(TENANT, payment) != ac.case_key(TENANT, other)
    assert ac.case_key(TENANT, payment) != ac.case_key(other, payment)


def test_a_matched_credit_reduces_post_dissolution_exposure_to_zero() -> None:
    evaluation, payment = dissolved_payment()
    case = content(evaluation, payment, (R.MATCHED, CREDIT_A))
    assert case.exposure == Decimal("0.00")
    assert case.amount == Decimal("2000.00")  # the gross value is kept
    assert case.credit_id == CREDIT_A
    assert not case.credit_unresolved


@pytest.mark.parametrize("status", [R.CONTESTED, R.AMBIGUOUS_CREDIT, R.INCOMPLETE])
def test_unresolved_credits_keep_the_amount_and_are_marked(status: dup.Reversal) -> None:
    evaluation, payment = dissolved_payment()
    case = content(evaluation, payment, (status, None))
    assert (case.exposure, case.credit_unresolved) == (Decimal("2000.00"), True)


def test_no_credit_keeps_the_amount_unmarked() -> None:
    evaluation, payment = dissolved_payment()
    case = content(evaluation, payment)
    assert (case.exposure, case.credit_unresolved) == (Decimal("2000.00"), False)


def test_other_kinds_have_no_exposure_measure() -> None:
    credit = row(date(2026, 9, 20), "-1200.00")
    case = ac.contents(evaluate([credit]), {}, {}, source=SOURCE)[credit.id]
    assert case.kinds == (K.UNMATCHED_CREDIT,)
    assert (case.exposure, case.credit_unresolved, case.credit_id) == (None, False, None)


def test_the_digest_changes_with_reversal_exposure_or_company_fact() -> None:
    evaluation, payment = dissolved_payment()
    base = content(evaluation, payment)
    assert content(evaluation, payment).digest == base.digest
    assert content(evaluation, payment, (R.CONTESTED, None)).digest != base.digest
    assert content(evaluation, payment, (R.MATCHED, CREDIT_A)).digest != base.digest
    rechecked = replace(DISSOLVED, check_id=UUID("00000000-0000-0000-0000-0000000000c2"))
    assert content(evaluation, payment, companies={S: rechecked}).digest != base.digest


def test_two_different_matched_credits_give_different_digests_at_zero_exposure() -> None:
    evaluation, payment = dissolved_payment()
    a = content(evaluation, payment, (R.MATCHED, CREDIT_A))
    b = content(evaluation, payment, (R.MATCHED, CREDIT_B))
    assert a.exposure == b.exposure == Decimal("0.00")
    assert a.digest != b.digest


def test_a_post_dissolution_flag_needs_a_reversal_status() -> None:
    evaluation, _ = dissolved_payment()
    with pytest.raises(KeyError):
        ac.contents(evaluation, {}, {S: DISSOLVED}, source=SOURCE)


# --- Lifecycle -------------------------------------------------------------------------

PAYMENT = UUID("00000000-0000-0000-0000-0000000000d1")
CASE = UUID("00000000-0000-0000-0000-0000000000d2")
TARGET = (SOURCE, SEP)
ST = ac.CaseStatus
CH = ac.Change


def flagged(digest: str = "d1", payment: UUID = PAYMENT, period: date = SEP) -> ac.CaseContent:
    return ac.CaseContent(
        payment=payment,
        source=SOURCE,
        period=period,
        kinds=(K.POST_DISSOLUTION,),
        severity=dup.Severity.HIGH,
        amount=Decimal("10.00"),
        reversal=R.NONE,
        credit_id=None,
        exposure=Decimal("10.00"),
        credit_unresolved=False,
        digest=digest,
    )


def existing(status: ac.CaseStatus, period: date = SEP, payment: UUID = PAYMENT) -> ac.ExistingCase:
    return ac.ExistingCase(CASE, payment, SOURCE, period, status, 3, "d1")


@pytest.mark.parametrize(
    ("prior", "now", "same", "expected"),
    [
        (None, True, True, CH.NEW),
        (None, True, False, CH.NEW),
        (None, False, True, None),
        (ST.REVIEW_REQUIRED, True, True, CH.MOVE_HEAD),
        (ST.REVIEW_REQUIRED, True, False, CH.NEW_VERSION),
        (ST.REVIEW_REQUIRED, False, True, CH.SUPERSEDE),
        (ST.CONFIRMED_BY_HUMAN, True, True, CH.MOVE_HEAD),
        (ST.CONFIRMED_BY_HUMAN, True, False, CH.REOPEN),
        (ST.CONFIRMED_BY_HUMAN, False, True, None),
        (ST.DISMISSED_BY_HUMAN, True, True, CH.MOVE_HEAD),
        (ST.DISMISSED_BY_HUMAN, True, False, CH.REOPEN),
        (ST.DISMISSED_BY_HUMAN, False, True, None),
        (ST.SUPERSEDED, True, True, CH.REOPEN),
        (ST.SUPERSEDED, True, False, CH.REOPEN),
        (ST.SUPERSEDED, False, True, None),
    ],
)
def test_lifecycle(
    prior: ac.CaseStatus | None, now: bool, same: bool, expected: ac.Change | None
) -> None:
    current = {PAYMENT: flagged("d1" if same else "d2")} if now else {}
    prior_cases = [] if prior is None else [existing(prior)]
    plan = ac.plan_cases(TARGET, current, prior_cases)
    if expected is None:
        assert plan == []
    else:
        [(change, payment, case)] = plan
        assert (change, payment) == (expected, PAYMENT)
        assert case == (None if expected is CH.SUPERSEDE else current[PAYMENT])


def test_another_months_cases_are_never_touched() -> None:
    august = existing(ST.REVIEW_REQUIRED, period=date(2026, 8, 1))
    other_source = replace(existing(ST.REVIEW_REQUIRED), source="other-source")
    assert ac.plan_cases(TARGET, {}, [august, other_source]) == []


def test_the_plan_is_in_payment_order() -> None:
    first = UUID("00000000-0000-0000-0000-000000000001")
    second = UUID("00000000-0000-0000-0000-000000000002")
    plan = ac.plan_cases(
        TARGET, {second: flagged(payment=second), first: flagged(payment=first)}, []
    )
    assert [p for _, p, _ in plan] == [first, second]


def test_decision_codes_map_to_statuses() -> None:
    assert ac.DECISION_STATUS == {
        ac.Decision.NO_ISSUE: ST.DISMISSED_BY_HUMAN,
        ac.Decision.CREDIT_CLEARED: ST.DISMISSED_BY_HUMAN,
        ac.Decision.RECOVERY_REQUESTED: ST.CONFIRMED_BY_HUMAN,
        ac.Decision.BUDGET_HOLDER_QUERY: None,
    }
