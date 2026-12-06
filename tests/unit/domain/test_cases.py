"""SPA-10 case domain: exposure arithmetic, grouping, statuses, digests (pure, no database)."""

from decimal import Decimal, localcontext

import pytest

from spa.domain.cases import Exposure, ExposureError
from spa.domain.money import Money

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
