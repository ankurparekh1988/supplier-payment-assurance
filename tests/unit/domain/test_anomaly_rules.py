"""``anom/1`` flags: each rule at its threshold and one step either side (SPA-16)."""

import random
from datetime import date, timedelta

import pytest

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup
from tests.unit.domain.anomaly_builders import (
    SEP,
    S,
    evaluate,
    fact,
    history,
    outcome,
    row,
)

K = anom.Kind
V = anom.Verdict
LOW, MEDIUM, HIGH = dup.Severity.LOW, dup.Severity.MEDIUM, dup.Severity.HIGH
# Four £-amount payments inside the 92 days before 20 September, all in current slots.
HISTORY_DAYS = (date(2026, 7, 1), date(2026, 7, 20), date(2026, 8, 10), date(2026, 9, 1))


def flags_of(evaluation: anom.Evaluation, kind: anom.Kind) -> list[anom.Flag]:
    return [f for f in evaluation.flags if f.kind is kind]


# --- Unmatched credits -----------------------------------------------------------------


def test_a_credit_with_no_equal_positive_in_any_publication_is_flagged() -> None:
    credit = row(date(2026, 9, 20), "-1200.00")
    result = evaluate([credit])
    assert outcome(result, credit, K.UNMATCHED_CREDIT).verdict is V.FLAGGED
    [flag] = flags_of(result, K.UNMATCHED_CREDIT)
    assert flag.payment == credit and flag.severity is LOW


def test_a_backdated_positive_in_a_later_publication_clears_the_credit() -> None:
    credit = row(date(2026, 9, 20), "-1200.00")
    later = row(date(2026, 8, 25), "1200.00", period=date(2026, 11, 1))
    found = outcome(evaluate([credit, later]), credit, K.UNMATCHED_CREDIT)
    assert found.verdict is V.CLEAR and ("candidates", "1") in found.evidence


@pytest.mark.parametrize(("day", "verdict"), [(20, V.CLEAR), (19, V.FLAGGED)])
def test_credit_window_edge(day: int, verdict: anom.Verdict) -> None:
    # 20 August is 31 days before 20 September; 19 August is 32.
    credit = row(date(2026, 9, 20), "-700.00")
    positive = row(date(2026, 8, day), "700.00")
    assert outcome(evaluate([credit, positive]), credit, K.UNMATCHED_CREDIT).verdict is verdict


@pytest.mark.parametrize(("amount", "severity"), [("-5000.00", MEDIUM), ("-4999.99", LOW)])
def test_credit_severity(amount: str, severity: dup.Severity) -> None:
    [flag] = flags_of(evaluate([row(date(2026, 9, 20), amount)]), K.UNMATCHED_CREDIT)
    assert flag.severity is severity


# --- Unusual amounts -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("median", "amount", "verdict"),
    [
        ("100.00", "1099.99", V.CLEAR),
        ("100.00", "1100.00", V.FLAGGED),
        ("300.00", "1499.99", V.CLEAR),
        ("300.00", "1500.00", V.FLAGGED),
    ],
)
def test_unusual_amount_threshold(median: str, amount: str, verdict: anom.Verdict) -> None:
    # The minimum is max(5 x median, median + £1,000): £1,100 at £100, £1,500 at £300.
    target = row(date(2026, 9, 20), amount)
    result = evaluate([*history(median, *HISTORY_DAYS), target])
    assert outcome(result, target, K.UNUSUAL_AMOUNT).verdict is verdict


@pytest.mark.parametrize(
    ("median", "amount", "verdict", "severity"),
    [
        ("1000.00", "5000.00", V.FLAGGED, MEDIUM),
        ("1000.00", "4999.99", V.CLEAR, None),
        ("100.00", "1099.99", V.CLEAR, None),
    ],
)
def test_both_thresholds_must_hold(
    median: str, amount: str, verdict: anom.Verdict, severity: dup.Severity | None
) -> None:
    # At £1,000 the ratio binds; at £100 the £1,000 margin binds though 1,099.99 > 5x.
    target = row(date(2026, 9, 20), amount)
    result = evaluate([*history(median, *HISTORY_DAYS), target])
    assert outcome(result, target, K.UNUSUAL_AMOUNT).verdict is verdict
    found = [f.severity for f in flags_of(result, K.UNUSUAL_AMOUNT)]
    assert found == ([] if severity is None else [severity])


# --- Off-cycle timing ------------------------------------------------------------------

EVERY_28 = (date(2026, 6, 10), date(2026, 7, 8), date(2026, 8, 5), date(2026, 9, 2))


@pytest.mark.parametrize(("day", "verdict"), [(9, V.FLAGGED), (10, V.CLEAR)])
def test_off_cycle_at_a_quarter_of_the_cycle(day: int, verdict: anom.Verdict) -> None:
    # g = 28 days, g / 4 = 7: 9 September is 7 days after 2 September, 10 September 8.
    target = row(date(2026, 9, day), "500.00")
    result = evaluate([*history("600.00", *EVERY_28), target])
    assert outcome(result, target, K.OFF_CYCLE).verdict is verdict
    if verdict is V.FLAGGED:
        assert [f.severity for f in flags_of(result, K.OFF_CYCLE)] == [LOW]


def test_off_cycle_needs_500_pounds() -> None:
    target = row(date(2026, 9, 9), "499.99")
    result = evaluate([*history("600.00", *EVERY_28), target])
    assert outcome(result, target, K.OFF_CYCLE).verdict is V.NOT_APPLICABLE


def test_a_cycle_under_21_days_is_clear() -> None:
    every_20 = (date(2026, 7, 1), date(2026, 7, 21), date(2026, 8, 10), date(2026, 8, 30))
    target = row(date(2026, 9, 4), "900.00")
    result = evaluate([*history("900.00", *every_20), target])
    assert outcome(result, target, K.OFF_CYCLE).verdict is V.CLEAR


# --- Payments after dissolution --------------------------------------------------------

DISSOLVED = fact(dissolved=date(2026, 9, 1), status="dissolved")


@pytest.mark.parametrize(
    ("paid", "verdict"),
    [(date(2026, 9, 1), V.FLAGGED), (date(2026, 9, 2), V.FLAGGED), (date(2026, 8, 31), V.CLEAR)],
)
def test_after_dissolution_is_high(paid: date, verdict: anom.Verdict) -> None:
    target = row(paid, "250.00", period=SEP)
    result = evaluate([target], companies={S: DISSOLVED})
    assert outcome(result, target, K.POST_DISSOLUTION).verdict is verdict
    severities = [f.severity for f in flags_of(result, K.POST_DISSOLUTION)]
    assert severities == ([HIGH] if verdict is V.FLAGGED else [])


def test_the_company_evidence_names_its_facts_check_and_link_method() -> None:
    target = row(date(2026, 9, 2), "250.00", period=SEP)
    found = outcome(evaluate([target], companies={S: DISSOLVED}), target, K.POST_DISSOLUTION)
    assert dict(found.evidence) == {
        "company": "01234567", "status": "dissolved", "incorporated_on": "2010-01-01",
        "dissolved_on": "2026-09-01", "checked_at": "2026-12-31T04:00:00+00:00",
        "method": "AUTO_EXACT_CURRENT", "check": str(DISSOLVED.check_id),
    }  # fmt: skip


def test_a_non_company_supplier_is_not_applicable() -> None:
    target = row(date(2026, 9, 2), "250.00")
    assert outcome(evaluate([target]), target, K.POST_DISSOLUTION).verdict is V.NOT_APPLICABLE


# --- History construction --------------------------------------------------------------


def test_history_is_as_published_by_the_target() -> None:
    # A payment dated 1 September but published in October was not known in September:
    # it never joins a September row's history, and adding it changes nothing there.
    rows = [*history("100.00", *HISTORY_DAYS[:3]), row(date(2026, 9, 20), "1100.00")]
    late = row(date(2026, 9, 1), "100.00", period=date(2026, 10, 1))
    without, with_late = evaluate(rows), evaluate([*rows, late])
    september = [r.id for r in rows if r.period == SEP]
    assert {k: without.outcomes[k] for k in september} == {
        k: with_late.outcomes[k] for k in september
    }
    target = rows[-1]
    assert outcome(with_late, target, K.UNUSUAL_AMOUNT).gap is anom.Gap.INSUFFICIENT_HISTORY


def test_history_is_strictly_earlier_in_canonical_order() -> None:
    day = date(2026, 9, 20)
    first = row(day, "2000.00", record=5)
    second = row(day, "100.00", record=6)
    rows = [*history("100.00", *HISTORY_DAYS[:3]), first, second]
    result = evaluate(rows)
    assert outcome(result, first, K.UNUSUAL_AMOUNT).gap is anom.Gap.INSUFFICIENT_HISTORY
    assert ("history", "4") in outcome(result, second, K.UNUSUAL_AMOUNT).evidence


def test_the_amount_rule_names_the_payments_it_used_in_canonical_order() -> None:
    # A later publication never joins: the evidence lists only what September knew.
    rows = [*history("100.00", *HISTORY_DAYS), row(date(2026, 9, 20), "1100.00")]
    late = row(date(2026, 9, 1), "100.00", period=date(2026, 10, 1))
    result = evaluate([*rows, late])
    target = rows[-1]
    used = [r for r in rows[:-1] if r.date >= target.date - timedelta(days=anom.HISTORY_DAYS)]
    evidence = dict(outcome(result, target, K.UNUSUAL_AMOUNT).evidence)
    assert evidence["payments"] == ",".join(str(r.id) for r in sorted(used, key=lambda r: r.order))
    assert str(late.id) not in evidence["payments"]
    assert "payments" not in dict(outcome(result, target, K.OFF_CYCLE).evidence)


# --- Output shape ----------------------------------------------------------------------


def test_every_target_row_has_four_outcomes_in_kind_order() -> None:
    rows = [row(date(2026, 9, 20), "-50.00"), row(date(2026, 9, 21), "50.00")]
    rows.append(row(date(2026, 8, 1), "50.00"))  # August: history, not a target
    result = evaluate(rows)
    assert set(result.outcomes) == {r.id for r in rows if r.period == SEP}
    for outcomes in result.outcomes.values():
        assert [o.kind for o in outcomes] == list(anom.Kind)


def test_counts_record_evaluated_gap_and_not_applicable_per_kind() -> None:
    credit, positive = row(date(2026, 9, 20), "-50.00"), row(date(2026, 9, 21), "50.00")
    counts = evaluate([credit, positive]).counts
    assert counts[(K.UNMATCHED_CREDIT, V.FLAGGED, None)] == 1
    assert counts[(K.UNMATCHED_CREDIT, V.NOT_APPLICABLE, None)] == 1
    assert counts[(K.UNUSUAL_AMOUNT, V.GAP, anom.Gap.INSUFFICIENT_HISTORY)] == 1
    assert counts[(K.POST_DISSOLUTION, V.NOT_APPLICABLE, None)] == 2
    assert sum(counts.values()) == 2 * len(anom.Kind)


def test_evaluate_ignores_input_order() -> None:
    rows = [
        *history("100.00", *HISTORY_DAYS),
        row(date(2026, 9, 20), "1100.00"),
        row(date(2026, 9, 21), "-80.00"),
        row(date(2026, 9, 9), "500.00"),
    ]
    shuffled = rows[:]
    random.Random(7).shuffle(shuffled)  # noqa: S311 - a fixed test order
    assert evaluate(rows) == evaluate(shuffled)


# --- Freezing --------------------------------------------------------------------------


def test_fingerprint_matches_the_frozen_value() -> None:
    assert anom.require_frozen() == anom.fingerprint() == anom.EXPECTED_FINGERPRINT


def test_a_changed_constant_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(anom, "MIN_HISTORY", 3)
    with pytest.raises(dup.RuleNotFrozenError):
        anom.require_frozen()
