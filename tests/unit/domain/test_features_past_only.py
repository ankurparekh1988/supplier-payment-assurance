"""``feat/2``: past-only, supplier-relative features, as published by the row's month (SPA-34)."""

import math
import random
from datetime import date
from uuid import UUID

import pytest

from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from tests.unit.domain.anomaly_builders import LEEDS, SEP, history, row, slots

TENANT = UUID("00000000-0000-0000-0000-0000000000f1")
OTHER = UUID("00000000-0000-0000-0000-0000000000f2")
OCT = date(2026, 10, 1)
# Four payments inside the 92 days before 20 September, in current slots.
DAYS = (date(2026, 7, 1), date(2026, 7, 20), date(2026, 8, 10), date(2026, 9, 1))


def scoped(rows: list[dup.Row], tenant: UUID = TENANT) -> list[feat.Payment]:
    return [feat.Payment(tenant, r) for r in rows]


def run(
    rows: list[dup.Row],
    *,
    states: dict[date, dup.SlotState] | None = None,
    as_of: date = SEP,
) -> dict[UUID, feat.Features | feat.Unscored]:
    return feat.features(LEEDS, scoped(rows), slots(states), as_of)


def test_features_describe_the_row_against_its_own_supplier_history() -> None:
    earlier = [*history("100.00", *DAYS[:3]), row(DAYS[3], "400.00")]
    target = row(date(2026, 9, 24), "800.00")
    found = run([*earlier, target])[target.id]
    assert isinstance(found, feat.Features)
    logs = [math.log(100.0)] * 3 + [math.log(400.0)]
    mean = sum(logs) / 4
    sd = math.sqrt(sum((x - mean) ** 2 for x in logs) / 4)
    assert found.log_amount_z == pytest.approx((math.log(800.0) - mean) / sd)
    # Intervals 19, 21 and 22 days: median 21; the last payment was 23 days earlier.
    assert found.gap_ratio == pytest.approx(math.log1p(23 / 21))
    # History days 1, 20, 10 and 1: day 20 is the nearest, 4 days away.
    assert found.day_distance == 4
    assert found.burst_ratio == 0.0  # nothing in the 7 days before it: log1p keeps 0
    assert found.log_history_length == pytest.approx(math.log(4))


def test_day_distance_wraps_around_the_month_end() -> None:
    days = (date(2026, 7, 2), date(2026, 8, 2), date(2026, 9, 1), date(2026, 9, 2))
    target = row(date(2026, 9, 30), "100.00")
    found = run([*history("100.00", *days), target])[target.id]
    assert isinstance(found, feat.Features)
    assert found.day_distance == 2  # 30 to 1 across the month end, not 29


def test_burst_ratio_is_recent_payments_over_the_history_rate() -> None:
    days = (date(2026, 7, 1), date(2026, 8, 1), date(2026, 9, 12), date(2026, 9, 13))
    target = row(date(2026, 9, 20), "100.00")
    found = run([*history("100.00", *days), target])[target.id]
    assert isinstance(found, feat.Features)
    # 13 September is exactly 7 days back and counts; 12 September does not.
    # Four payment dates over 92 days expect 4 * 7 / 92 in any 7 days.
    assert found.burst_ratio == pytest.approx(math.log1p(1 / (4 * 7 / 92)))


def test_a_batch_supplier_is_timed_by_its_distinct_payment_dates() -> None:
    # Two payments on 1 July and two on 1 August: two distinct dates, 31 days apart.
    days = (date(2026, 7, 1), date(2026, 7, 1), date(2026, 8, 1), date(2026, 8, 1))
    target = row(date(2026, 9, 20), "100.00")
    found = run([*history("100.00", *days), target])[target.id]
    assert isinstance(found, feat.Features)
    assert found.gap_ratio == pytest.approx(math.log1p(50 / 31))  # not 50 over a 0-day median
    assert found.log_history_length == pytest.approx(math.log(4))  # still counts payments


def test_repeated_payments_on_a_recent_date_count_as_one_burst_date() -> None:
    # Three payments on 14 September: one distinct recent date among three distinct dates.
    days = (
        date(2026, 7, 1),
        date(2026, 8, 1),
        date(2026, 9, 14),
        date(2026, 9, 14),
        date(2026, 9, 14),
    )
    target = row(date(2026, 9, 20), "100.00")
    found = run([*history("100.00", *days), target])[target.id]
    assert isinstance(found, feat.Features)
    assert found.burst_ratio == pytest.approx(math.log1p(1 / (3 * 7 / 92)))


def test_a_history_on_one_distinct_date_keeps_the_one_day_floor() -> None:
    days = (date(2026, 7, 1),) * 4
    target = row(date(2026, 9, 20), "100.00")
    found = run([*history("100.00", *days), target])[target.id]
    assert isinstance(found, feat.Features)
    assert found.gap_ratio == pytest.approx(math.log1p(81 / 1))  # no interval: 1 day
    assert found.burst_ratio == 0.0
    assert all(math.isfinite(v) for v in found.vector())


@pytest.mark.parametrize(("a", "b", "expected"), [(31, 2, 2), (31, 3, 3), (31, 4, 4), (1, 16, 15)])
def test_day_distance_is_circular_over_31_days(a: int, b: int, expected: int) -> None:
    assert feat.cycle_distance(a, b) == feat.cycle_distance(b, a) == expected


def test_the_feature_vector_is_in_fixed_order() -> None:
    f = feat.Features(0.5, 1.25, 3, 2.0, 1.5)
    assert f.vector() == (0.5, 1.25, 3.0, 2.0, 1.5)
    assert feat.FEATURE_VERSION == "feat/2"


def test_the_spread_floor_keeps_constant_history_finite() -> None:
    target = row(date(2026, 9, 20), "200.00")
    found = run([*history("100.00", *DAYS), target])[target.id]
    assert isinstance(found, feat.Features)
    assert found.log_amount_z == pytest.approx(math.log(2.0) / feat.SD_FLOOR)


def test_only_positive_rows_published_in_the_month_are_returned() -> None:
    earlier = history("100.00", *DAYS)
    target = row(date(2026, 9, 20), "800.00")
    credit = row(date(2026, 9, 21), "-100.00")
    found = run([*earlier, target, credit])
    # 1 September is published in September too; the credit and August's rows are not scored.
    assert list(found) == [earlier[3].id, target.id]


def test_a_later_publication_leaves_earlier_features_unchanged() -> None:
    target = row(date(2026, 9, 20), "800.00")
    base = [*history("100.00", *DAYS), target]
    before = run(base)
    # Published in October, dated in August and September: never part of September's history.
    late = [
        row(date(2026, 8, 25), "9000.00", period=OCT),
        row(date(2026, 9, 15), "9000.00", period=OCT),
    ]
    assert run(base + late) == before


def test_a_changed_later_amount_leaves_earlier_features_unchanged() -> None:
    target = row(date(2026, 9, 20), "800.00")
    base = [*history("100.00", *DAYS), target]
    after_small = row(date(2026, 9, 28), "50.00")
    after_large = row(date(2026, 9, 28), "50000.00", record=after_small.record)
    october = row(date(2026, 10, 2), "70.00", period=OCT)
    first = run([*base, after_small, october])[target.id]
    second = run([*base, after_large, october])[target.id]
    assert first == second == run(base)[target.id]


def test_a_backdated_row_without_coverage_is_unscored() -> None:
    # Dated 15 July: its history starts in April, which is absent.
    backdated = row(date(2026, 7, 15), "800.00", period=SEP)
    current = row(date(2026, 9, 20), "800.00")
    found = run(
        [*history("100.00", *DAYS), backdated, current],
        states={date(2026, 4, 1): dup.SlotState.ABSENT},
    )
    assert found[backdated.id] is feat.Unscored.HISTORY_GAP
    assert isinstance(found[current.id], feat.Features)


def test_a_missing_month_inside_the_history_is_unscored() -> None:
    target = row(date(2026, 9, 20), "800.00")
    found = run(
        [*history("100.00", *DAYS), target], states={date(2026, 7, 1): dup.SlotState.PENDING}
    )
    assert found[target.id] is feat.Unscored.HISTORY_GAP


def test_short_history_is_unscored_never_zero() -> None:
    target = row(date(2026, 9, 20), "800.00")
    first = row(date(2026, 9, 2), "100.00", supplier=UUID(int=99))
    found = run([*history("100.00", *DAYS[:3]), target, first])
    assert found[target.id] is feat.Unscored.INSUFFICIENT_HISTORY
    assert found[first.id] is feat.Unscored.INSUFFICIENT_HISTORY


def test_history_older_than_92_days_is_not_counted() -> None:
    target = row(date(2026, 9, 20), "800.00")
    old = row(date(2026, 6, 19), "100.00")  # 93 days back
    found = run([old, *history("100.00", *DAYS[:3]), target])
    assert found[target.id] is feat.Unscored.INSUFFICIENT_HISTORY


def test_features_are_identical_across_runs() -> None:
    rows = [*history("100.00", *DAYS), *history("120.00", *DAYS, supplier=UUID(int=7))]
    rows += [row(date(2026, 9, d), f"{d * 37}.13") for d in (5, 20, 20, 29)]
    rows += [row(date(2026, 9, 20), "75.00", supplier=UUID(int=7))]
    first = run(rows)
    shuffled = rows[:]
    random.Random(4).shuffle(shuffled)  # noqa: S311 - a fixed test order
    second = run(shuffled)
    assert first == second
    assert list(first) == list(second)  # canonical order too


def test_rows_from_two_tenants_are_refused() -> None:
    target = row(date(2026, 9, 20), "800.00")
    payments = [*scoped(history("100.00", *DAYS)), feat.Payment(OTHER, target)]
    with pytest.raises(feat.MixedTenantsError):
        feat.features(LEEDS, payments, slots(), SEP)
