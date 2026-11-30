import itertools
import json
import re
from decimal import ROUND_DOWN, ROUND_HALF_EVEN, Decimal, localcontext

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


@pytest.mark.parametrize(
    "value", ["1e30", Decimal("1e30"), 10**30, "1000000000000", "-1000000000000"]
)
def test_out_of_range_amounts_raise_money_error_not_invalid_operation(value: object) -> None:
    with pytest.raises(MoneyError):
        Money(value)  # type: ignore[arg-type]


def test_largest_supported_amount() -> None:
    assert str(Money("999999999999.99")) == "999999999999.99"


@pytest.mark.parametrize(
    "raw", ['{"amount": "1e30"}', '{"amount": 1000000000000000000000000000000}']
)
def test_boundary_out_of_range_is_a_validation_error(raw: str) -> None:
    with pytest.raises(ValidationError):
        _Body.model_validate_json(raw)


@pytest.mark.parametrize("raw", ["1e3", "1_000", "+5", " 5", "5 ", "١٢", "5.", ".5"])
def test_boundary_strings_must_match_the_published_pattern(raw: str) -> None:
    with pytest.raises(ValidationError):
        _Body.model_validate({"amount": raw})


@pytest.mark.parametrize("value", ["-0", "-0.004", Decimal("-0.00"), "-0.00"])
def test_negative_zero_is_normalized(value: str | Decimal) -> None:
    money = Money(value)
    assert str(money) == "0.00"
    assert _Body.model_validate({"amount": money}).model_dump(mode="json") == {"amount": "0.00"}


@pytest.mark.parametrize(
    "value", ["999999999999.995", "-999999999999.995", "999999999999.999", "999999999999.9951"]
)
def test_values_that_round_to_one_trillion_are_rejected(value: str) -> None:
    with pytest.raises(MoneyError):
        Money(value)


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("999999999999.994", "999999999999.99"),
        ("-999999999999.994", "-999999999999.99"),
        ("999999999999.985", "999999999999.98"),  # tie rounds to even
        ("999999999999.99", "999999999999.99"),
        ("0.0050000000000000000000000000000000000001", "0.01"),
    ],
)
def test_largest_amounts_round_within_range(value: str, expected: str) -> None:
    assert str(Money(value)) == expected


def test_addition_and_subtraction_overflow_raise_money_error() -> None:
    top = Money("999999999999.99")
    with pytest.raises(MoneyError):
        top + Money("0.01")
    with pytest.raises(MoneyError):
        -top - Money("0.01")


def test_results_do_not_depend_on_the_callers_decimal_context() -> None:
    with localcontext() as ctx:
        ctx.prec = 3
        ctx.rounding = ROUND_DOWN
        assert str(Money("123456.785")) == "123456.78"
        assert str(Money("123456.78") + Money("0.01")) == "123456.79"
        assert str(total([Money("999999999999.99"), Money("-0.01")])) == "999999999999.98"
        assert str(-Money("123456.78")) == "-123456.78"


_CANCELLING = [Money("900000000000.00"), Money("200000000000.00"), Money("-200000000000.00")]


@pytest.mark.parametrize("order", list(itertools.permutations(_CANCELLING)))
def test_total_does_not_depend_on_order(order: tuple[Money, ...]) -> None:
    assert str(total(order)) == "900000000000.00"


def test_total_out_of_range_raises_money_error() -> None:
    with pytest.raises(MoneyError):
        total([Money("600000000000.00"), Money("400000000000.00")])


def test_boundary_schemas_match_what_is_accepted_and_returned() -> None:
    validation = _Body.model_json_schema(mode="validation")["properties"]["amount"]
    integer, text = validation["anyOf"]
    assert integer == {"type": "integer", "minimum": -999999999999, "maximum": 999999999999}
    assert text["type"] == "string"
    serialization = _Body.model_json_schema(mode="serialization")["properties"]["amount"]
    assert serialization["type"] == "string"
    for accepted in (integer["maximum"], integer["minimum"], 0):
        _Body.model_validate_json(json.dumps({"amount": accepted}))
    for rejected in (integer["maximum"] + 1, integer["minimum"] - 1):
        with pytest.raises(ValidationError):
            _Body.model_validate_json(json.dumps({"amount": rejected}))
    for value in ("999999999999.99", "-12.5", "7"):
        assert re.fullmatch(text["pattern"], value)
        dumped = _Body.model_validate_json(json.dumps({"amount": value})).model_dump_json()
        assert re.fullmatch(serialization["pattern"], json.loads(dumped)["amount"])
    assert not re.fullmatch(text["pattern"], "1000000000000")
    with pytest.raises(ValidationError):
        _Body.model_validate_json('{"amount": "1000000000000"}')


def test_python_callers_may_pass_exact_decimals_at_the_boundary() -> None:
    assert str(_Body.model_validate({"amount": Decimal("12.5")}).amount) == "12.50"
    with pytest.raises(ValidationError):
        _Body.model_validate({"amount": Decimal("12.505")})
