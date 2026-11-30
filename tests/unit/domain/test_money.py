from decimal import ROUND_HALF_EVEN, Decimal

import pytest
from hypothesis import given
from hypothesis import strategies as st
from pydantic import BaseModel, ValidationError

from spa.domain.money import GbpAmount, Money, MoneyError, total

decimals = st.decimals(
    min_value=Decimal("-1e9"), max_value=Decimal("1e9"), allow_nan=False, allow_infinity=False
)
pennies = st.integers(min_value=-(10**11), max_value=10**11)


@given(st.floats(allow_nan=True, allow_infinity=True))
def test_float_is_always_rejected(value: float) -> None:
    with pytest.raises(MoneyError):
        Money(value)  # type: ignore[arg-type]


@pytest.mark.parametrize("value", [True, False, None, b"1", [1], Decimal("NaN"), Decimal("Inf")])
def test_non_money_inputs_are_rejected(value: object) -> None:
    with pytest.raises(MoneyError):
        Money(value)  # type: ignore[arg-type]


@given(decimals)
def test_rounds_half_even_to_the_penny(value: Decimal) -> None:
    assert Money(value).amount == value.quantize(Decimal("0.01"), rounding=ROUND_HALF_EVEN)
    assert Money(value).amount.as_tuple().exponent == -2


@pytest.mark.parametrize(
    ("given_value", "expected"),
    [("1.005", "1.00"), ("1.015", "1.02"), ("1.025", "1.02"), ("-1.005", "-1.00"), ("2", "2.00")],
)
def test_banker_rounding_examples(given_value: str, expected: str) -> None:
    assert str(Money(given_value)) == expected


@given(pennies, pennies)
def test_addition_and_subtraction_are_exact(a: int, b: int) -> None:
    x, y = Money(Decimal(a) / 100), Money(Decimal(b) / 100)
    assert (x + y).amount == (Decimal(a) + Decimal(b)) / 100
    assert (x - y).amount == (Decimal(a) - Decimal(b)) / 100
    assert -(-x) == x  # noqa: RUF100, B002 - negation round trip is the point


@given(st.lists(pennies, max_size=50))
def test_total_matches_integer_pence(values: list[int]) -> None:
    assert total(Money(Decimal(v) / 100) for v in values).amount == Decimal(sum(values)) / 100


def test_arithmetic_refuses_non_money() -> None:
    with pytest.raises(TypeError):
        Money("1") + 1  # type: ignore[operator]
    with pytest.raises(TypeError):
        Money("1") + 0.5  # type: ignore[operator]


def test_value_semantics() -> None:
    assert Money("10") == Money("10.00")
    assert Money("1") < Money("2")
    assert Money("-1").is_negative
    assert hash(Money("3")) == hash(Money("3.00"))
    assert repr(Money("4.5")) == "Money('4.50')"
    with pytest.raises(AttributeError):
        Money("1").amount = Decimal("2")  # type: ignore[misc]


class _Body(BaseModel):
    amount: GbpAmount


@pytest.mark.parametrize("raw", ['{"amount": "12.50"}', '{"amount": 12}', '{"amount": "-3"}'])
def test_boundary_accepts_strings_and_integers(raw: str) -> None:
    body = _Body.model_validate_json(raw)
    assert isinstance(body.amount, Money)
    assert body.model_dump(mode="json")["amount"] == str(body.amount)


@pytest.mark.parametrize(
    "raw",
    [
        '{"amount": 12.5}',  # JSON number with a fraction arrives as a float
        '{"amount": "12.505"}',  # more than 2 dp is rejected at a boundary, not rounded
        '{"amount": "abc"}',
        '{"amount": true}',
        '{"amount": null}',
    ],
)
def test_boundary_rejects_inexact_or_invalid_amounts(raw: str) -> None:
    with pytest.raises(ValidationError):
        _Body.model_validate_json(raw)
