"""The shared strict parsers for published council values, independent of any council."""

from datetime import date

import pytest

from spa.adapters.councils.parsing import (
    MAX_TEXT,
    ParseError,
    day_month_year,
    optional_money,
    optional_text,
)
from spa.app.normalize import Code, Field


def _refused(action: object) -> tuple[Code, Field | None]:
    with pytest.raises(ParseError) as caught:
        action()  # type: ignore[operator]
    return caught.value.code, caught.value.field


@pytest.mark.parametrize(
    ("published", "pounds"),
    [
        ("1250.00", "1250.00"),
        ("  12.5 ", "12.50"),
        ("-982410", "-982410.00"),
        ("0", "0.00"),
        ("1.005", "1.00"),  # half-even to the penny
        ("1.015", "1.02"),
        ("999999999999.994", "999999999999.99"),
    ],
)
def test_published_amounts_become_money(published: str, pounds: str) -> None:
    assert str(optional_money(published, Field.AMOUNT)) == pounds


@pytest.mark.parametrize("published", ["", "   "])
def test_an_empty_amount_is_absent(published: str) -> None:
    assert optional_money(published, Field.IRRECOVERABLE_VAT) is None


@pytest.mark.parametrize(
    "published",
    ["12,00", "£12", "+5", "1e3", ".5", "5.", "1 000", "NaN", "٣", "--1", "1.2.3"],
)
def test_any_other_amount_shape_is_invalid_format(published: str) -> None:
    refused = _refused(lambda: optional_money(published, Field.IRRECOVERABLE_VAT))
    assert refused == (Code.INVALID_FORMAT, Field.IRRECOVERABLE_VAT)


@pytest.mark.parametrize("published", ["999999999999.995", "1000000000000", "-1000000000000"])
def test_amounts_at_a_trillion_after_rounding_are_out_of_range(published: str) -> None:
    assert _refused(lambda: optional_money(published, Field.AMOUNT)) == (
        Code.OUT_OF_RANGE,
        Field.AMOUNT,
    )


def test_a_day_month_year_date_is_read_as_published() -> None:
    assert day_month_year(" 02/09/2026 ", Field.PAYMENT_DATE) == date(2026, 9, 2)
    assert day_month_year("29/02/2028", Field.PAYMENT_DATE) == date(2028, 2, 29)


@pytest.mark.parametrize(
    ("published", "code"),
    [
        ("", Code.MISSING_VALUE),
        ("  ", Code.MISSING_VALUE),
        ("2/9/2026", Code.INVALID_FORMAT),
        ("2026-09-02", Code.INVALID_FORMAT),
        ("02/09/26", Code.INVALID_FORMAT),
        ("31/02/2026", Code.INVALID_FORMAT),  # no such day
        ("29/02/2026", Code.INVALID_FORMAT),
        ("02/13/2026", Code.INVALID_FORMAT),
        ("٠٢/09/2026", Code.INVALID_FORMAT),  # non-ASCII digits
    ],
)
def test_other_dates_are_refused_with_their_code(published: str, code: Code) -> None:
    assert _refused(lambda: day_month_year(published, Field.PAYMENT_DATE)) == (
        code,
        Field.PAYMENT_DATE,
    )


def test_text_is_trimmed_and_empty_is_absent() -> None:
    assert optional_text("  Leeds  ", Field.REFERENCE) == "Leeds"
    assert optional_text(" \t ", Field.REFERENCE) is None


def test_text_is_bounded_after_trimming() -> None:
    assert MAX_TEXT == 500
    assert optional_text(" " + "x" * 500 + " ", Field.PURPOSE) == "x" * 500
    assert _refused(lambda: optional_text("x" * 501, Field.PURPOSE)) == (
        Code.TOO_LONG,
        Field.PURPOSE,
    )


def test_a_record_level_error_names_no_field() -> None:
    error = ParseError(Code.EMPTY_RECORD)
    assert (error.code, error.field, str(error)) == (Code.EMPTY_RECORD, None, "EMPTY_RECORD")
