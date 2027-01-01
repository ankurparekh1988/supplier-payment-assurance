"""``anom/1`` gaps: missing evidence is a coded reason with a count, never a flag (SPA-16)."""

from datetime import UTC, date, datetime
from typing import Literal

import pytest

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup
from tests.unit.domain.anomaly_builders import S, evaluate, fact, history, outcome, row

K, V, G = anom.Kind, anom.Verdict, anom.Gap
# All before September, so only the row under test is a target.
HISTORY_DAYS = (date(2026, 7, 1), date(2026, 7, 20), date(2026, 8, 10), date(2026, 8, 25))


def assert_gap(
    evaluation: anom.Evaluation, payment: dup.Row, kind: anom.Kind, gap: anom.Gap
) -> None:
    found = outcome(evaluation, payment, kind)
    assert (found.verdict, found.gap) == (V.GAP, gap)
    assert not [f for f in evaluation.flags if f.kind is kind]
    assert evaluation.counts[(kind, V.GAP, gap)] == 1


@pytest.mark.parametrize(
    "state",
    [
        dup.SlotState.ABSENT,
        dup.SlotState.PENDING,
        dup.SlotState.UNAVAILABLE,
        dup.SlotState.CURRENT_UNRESOLVED,
    ],
)
def test_a_slot_that_is_not_current_resolved_in_the_history_is_a_gap(
    state: dup.SlotState,
) -> None:
    target = row(date(2026, 9, 20), "5000.00")
    result = evaluate([*history("100.00", *HISTORY_DAYS), target], states={date(2026, 7, 1): state})
    assert_gap(result, target, K.UNUSUAL_AMOUNT, G.HISTORY_GAP)


def test_a_backdated_target_row_needs_earlier_slots() -> None:
    # Published in September but dated 15 July: its 92 days reach back to April, so a
    # missing April is a gap although June to September are all current.
    target = row(date(2026, 7, 15), "5000.00", period=date(2026, 9, 1))
    days = (date(2026, 5, 1), date(2026, 5, 20), date(2026, 6, 10), date(2026, 7, 1))
    result = evaluate(
        [*history("100.00", *days), target], states={date(2026, 4, 1): dup.SlotState.ABSENT}
    )
    assert_gap(result, target, K.UNUSUAL_AMOUNT, G.HISTORY_GAP)


def test_a_credit_needs_the_later_slots_that_could_hold_a_match() -> None:
    # A positive dated up to 20 September may be published as late as December.
    credit = row(date(2026, 9, 20), "-1200.00")
    result = evaluate([credit], states={date(2026, 12, 1): dup.SlotState.ABSENT})
    assert_gap(result, credit, K.UNMATCHED_CREDIT, G.HISTORY_GAP)


def test_an_unaligned_credit_is_a_gap() -> None:
    credit = row(date(2026, 5, 31), "-1200.00", period=date(2026, 9, 1))
    assert_gap(evaluate([credit]), credit, K.UNMATCHED_CREDIT, G.UNALIGNED)


@pytest.mark.parametrize(("count", "verdict"), [(3, V.GAP), (4, V.CLEAR)])
def test_four_earlier_payments_are_needed(count: int, verdict: anom.Verdict) -> None:
    target = row(date(2026, 9, 20), "150.00")
    result = evaluate([*history("100.00", *HISTORY_DAYS[:count]), target])
    found = outcome(result, target, K.UNUSUAL_AMOUNT)
    assert found.verdict is verdict
    if verdict is V.GAP:
        assert_gap(result, target, K.UNUSUAL_AMOUNT, G.INSUFFICIENT_HISTORY)


@pytest.mark.parametrize("gap", [G.COMPANY_NOT_LINKED, G.COMPANY_EVIDENCE_UNRELIABLE])
def test_missing_or_unreliable_company_evidence_is_a_gap(
    gap: Literal[anom.Gap.COMPANY_NOT_LINKED, anom.Gap.COMPANY_EVIDENCE_UNRELIABLE],
) -> None:
    target = row(date(2026, 9, 2), "250.00")
    assert_gap(evaluate([target], companies={S: gap}), target, K.POST_DISSOLUTION, gap)


@pytest.mark.parametrize(
    "company",
    [
        fact(dissolved=date(2026, 8, 1), status=""),
        fact(dissolved=date(2026, 8, 1), status="unknown"),
        fact(dissolved=date(2026, 8, 1), status="active"),
    ],
)
def test_a_missing_or_unknown_raw_status_is_a_gap_even_with_both_dates(
    company: anom.CompanyFact,
) -> None:
    target = row(date(2026, 9, 2), "250.00")
    result = evaluate([target], companies={S: company})
    assert_gap(result, target, K.POST_DISSOLUTION, G.COMPANY_STATUS_UNKNOWN)


@pytest.mark.parametrize(
    "company",
    [
        fact(incorporated=None, dissolved=date(2026, 8, 1), status="dissolved"),
        fact(incorporated=date(2026, 8, 2), dissolved=date(2026, 8, 1), status="dissolved"),
        fact(dissolved=None, status="dissolved"),
    ],
)
def test_unknown_company_dates_are_a_gap(company: anom.CompanyFact) -> None:
    target = row(date(2026, 9, 2), "250.00")
    result = evaluate([target], companies={S: company})
    assert_gap(result, target, K.POST_DISSOLUTION, G.COMPANY_DATES_UNKNOWN)


@pytest.mark.parametrize(("day", "verdict"), [(20, V.GAP), (10, V.CLEAR)])
def test_a_payment_after_the_check_with_no_dissolution_date_is_a_gap(
    day: int, verdict: anom.Verdict
) -> None:
    checked = fact(checked=datetime(2026, 9, 10, 12, 0, tzinfo=UTC))
    target = row(date(2026, 9, day), "250.00")
    result = evaluate([target], companies={S: checked})
    assert outcome(result, target, K.POST_DISSOLUTION).verdict is verdict
    if verdict is V.GAP:
        assert_gap(result, target, K.POST_DISSOLUTION, G.STATUS_AFTER_CHECK)
