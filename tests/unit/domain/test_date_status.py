"""A payment date's company status, from incorporation and dissolution dates only (SPA-15)."""

from datetime import date

import pytest

from spa.domain.screening import CompanyDates, DateStatus, date_status

INCORPORATED = date(2015, 3, 10)
DISSOLVED = date(2024, 6, 30)


def dates(
    incorporated: date | None = INCORPORATED,
    dissolved: date | None = None,
    status: str = "active",
) -> CompanyDates:
    return CompanyDates(incorporated, dissolved, status)


@pytest.mark.parametrize(
    ("paid", "expected"),
    [
        (date(2015, 3, 9), DateStatus.BEFORE_INCORPORATION),
        (date(2015, 3, 10), DateStatus.EXISTED),
        (date(2024, 6, 29), DateStatus.EXISTED),
        (date(2024, 6, 30), DateStatus.AFTER_DISSOLUTION),
        (date(2025, 1, 1), DateStatus.AFTER_DISSOLUTION),
    ],
)
def test_a_payment_before_during_and_after_the_company_s_life(
    paid: date, expected: DateStatus
) -> None:
    assert date_status(paid, dates(dissolved=DISSOLVED, status="dissolved")) is expected


def test_a_current_status_is_never_backdated() -> None:
    # Dissolved today, but the payment fell while the company existed.
    assert date_status(date(2020, 1, 1), dates(dissolved=DISSOLVED, status="dissolved")) is (
        DateStatus.EXISTED
    )
    # Active today says nothing about a payment before incorporation.
    assert date_status(date(2014, 1, 1), dates()) is DateStatus.BEFORE_INCORPORATION


def test_an_active_company_existed_on_any_date_from_incorporation() -> None:
    assert date_status(date(2026, 12, 1), dates()) is DateStatus.EXISTED


def test_a_missing_incorporation_date_is_unknown() -> None:
    assert date_status(date(2020, 1, 1), dates(incorporated=None)) is DateStatus.UNKNOWN


@pytest.mark.parametrize("status", ["dissolved", "converted-closed", "removed", "closed"])
def test_a_ceased_company_without_a_dissolution_date_is_unknown_after_incorporation(
    status: str,
) -> None:
    ceased = dates(status=status)
    assert date_status(date(2020, 1, 1), ceased) is DateStatus.UNKNOWN
    # Before incorporation is still known from the incorporation date alone.
    assert date_status(date(2014, 1, 1), ceased) is DateStatus.BEFORE_INCORPORATION


def test_reversed_dates_are_unknown_rather_than_guessed() -> None:
    reversed_ = dates(incorporated=date(2020, 1, 1), dissolved=date(2019, 1, 1))
    assert date_status(date(2019, 6, 1), reversed_) is DateStatus.UNKNOWN
