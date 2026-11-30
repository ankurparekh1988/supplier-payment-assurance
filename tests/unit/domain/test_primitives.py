import json
from datetime import UTC, date, datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from spa.domain.dates import days_between, london_date, require_utc, utc_from_iso
from spa.domain.ids import fixture_id, tenant_namespace
from spa.domain.money import Money
from spa.domain.schemas import FlagRecord, InvoiceRegistration, NormalizedPayment
from spa.testing.factory import TEST_TENANT, SyntheticFactory


def test_london_date_crosses_midnight_in_summer_not_winter() -> None:
    # 23:30 UTC is 00:30 the next day in London during BST, but the same day in GMT.
    assert london_date(datetime(2026, 7, 1, 23, 30, tzinfo=UTC)) == date(2026, 7, 2)
    assert london_date(datetime(2026, 1, 1, 23, 30, tzinfo=UTC)) == date(2026, 1, 1)


@pytest.mark.parametrize(
    "timestamp",
    [datetime(2026, 1, 1, 12), datetime(2026, 1, 1, 12, tzinfo=timezone(timedelta(hours=1)))],
)
def test_system_timestamps_must_be_utc(timestamp: datetime) -> None:
    with pytest.raises(ValueError):
        require_utc(timestamp)


def test_iso_parsing_requires_utc() -> None:
    assert utc_from_iso("2026-11-30T12:00:00Z") == datetime(2026, 11, 30, 12, tzinfo=UTC)
    with pytest.raises(ValueError):
        utc_from_iso("2026-11-30T12:00:00")


def test_days_between_is_symmetric() -> None:
    assert days_between(date(2026, 1, 1), date(2026, 1, 31)) == 30
    assert days_between(date(2026, 1, 31), date(2026, 1, 1)) == 30


def test_fixture_ids_are_deterministic_and_tenant_scoped() -> None:
    assert fixture_id("a", "supplier", "s1") == fixture_id("a", "supplier", "s1")
    assert fixture_id("a", "supplier", "s1") != fixture_id("b", "supplier", "s1")
    assert fixture_id("a", "supplier", "s1") != fixture_id("a", "invoice", "s1")
    assert tenant_namespace("a").version == 5


def test_factory_is_reproducible() -> None:
    first = SyntheticFactory(seed=7).payments(20, date(2026, 1, 1))
    second = SyntheticFactory(seed=7).payments(20, date(2026, 1, 1))
    assert first == second
    assert SyntheticFactory(seed=8).payments(20, date(2026, 1, 1)) != first
    assert all(p.tenant_id == fixture_id(TEST_TENANT, "tenant", TEST_TENANT) for p in first)


def test_supplier_names_do_not_depend_on_call_order() -> None:
    a, b = SyntheticFactory(seed=1), SyntheticFactory(seed=2)
    b.payments(5, date(2026, 1, 1))
    assert a.supplier("s3") == b.supplier("s3")


def test_redacted_payment_and_credit() -> None:
    factory = SyntheticFactory()
    credit = factory.payment("c1", None, "-120.00", date(2026, 2, 1))
    assert credit.is_redacted
    assert credit.amount == Money("-120")


def test_schemas_reject_unknown_fields_and_are_frozen() -> None:
    payment = SyntheticFactory().payment("p", None, "1", date(2026, 1, 1))
    data = payment.model_dump() | {"unexpected": "x"}
    with pytest.raises(ValidationError):
        NormalizedPayment.model_validate(data)
    with pytest.raises(ValidationError):
        payment.amount = Money("2")


def test_invoice_registration_must_be_labelled_simulated() -> None:
    factory = SyntheticFactory()
    invoice = factory.invoice(factory.supplier("s1"), "INV-1", "99.99", date(2026, 3, 1))
    assert invoice.simulated is True
    body = invoice.model_dump(mode="json") | {"simulated": False}
    with pytest.raises(ValidationError):
        InvoiceRegistration.model_validate(body)


def test_flag_needs_evidence_a_bounded_score_and_utc_time() -> None:
    evidence = (fixture_id(TEST_TENANT, "payment", "p1"),)
    tenant = fixture_id(TEST_TENANT, "tenant", TEST_TENANT)
    good = {
        "tenant_id": tenant,
        "rule_version": "dup-exact@1",
        "evidence_ids": evidence,
        "score": "0.9",
        "raised_at": datetime(2026, 1, 1, tzinfo=UTC),
    }
    FlagRecord.model_validate(good)
    for bad in (
        {"evidence_ids": ()},
        {"score": "1.5"},
        {"rule_version": "Dup Exact"},
        {"raised_at": datetime(2026, 1, 1)},
    ):
        with pytest.raises(ValidationError):
            FlagRecord.model_validate(good | bad)


def test_zero_offset_zones_are_converted_to_utc() -> None:
    from zoneinfo import ZoneInfo

    london_winter = datetime(2026, 1, 1, 12, tzinfo=ZoneInfo("Europe/London"))
    converted = require_utc(london_winter)
    assert converted.tzinfo is UTC
    assert (converted + timedelta(days=180)).utcoffset() == timedelta(0)


def test_supplier_names_are_unique() -> None:
    factory = SyntheticFactory()
    names = [factory.supplier(f"s{i}").name for i in range(200)]
    assert len(set(names)) == len(names)


def test_payment_keys_are_stable_across_calls() -> None:
    factory = SyntheticFactory(seed=1)
    first = factory.payments(3, date(2026, 1, 1))
    assert factory.payments(3, date(2026, 1, 1)) == first
    assert factory.payments(5, date(2026, 1, 1))[:3] == first


def test_flag_score_refuses_floats() -> None:
    tenant = fixture_id(TEST_TENANT, "tenant", TEST_TENANT)
    body = {
        "tenant_id": str(tenant),
        "rule_version": "dup-exact@1",
        "evidence_ids": [str(tenant)],
        "raised_at": "2026-01-01T00:00:00Z",
    }
    FlagRecord.model_validate_json(json.dumps(body | {"score": "0.9"}))
    with pytest.raises(ValidationError):
        FlagRecord.model_validate_json(json.dumps(body | {"score": 0.9}))


@pytest.mark.parametrize(("slug", "kind"), [("a:b", "supplier"), ("a", "supplier:x")])
def test_fixture_id_parts_cannot_be_ambiguous(slug: str, kind: str) -> None:
    with pytest.raises(ValueError):
        fixture_id(slug, kind, "k")


def test_fixture_key_may_contain_a_colon() -> None:
    assert fixture_id("a", "supplier", "x:y") != fixture_id("a", "supplier", "x")


def _invoice_json() -> dict[str, object]:
    factory = SyntheticFactory()
    invoice = factory.invoice(factory.supplier("s1"), "INV-1", "99.99", date(2026, 3, 1))
    return invoice.model_dump(mode="json")


def _flag_json() -> dict[str, object]:
    tenant = str(fixture_id(TEST_TENANT, "tenant", TEST_TENANT))
    return {
        "tenant_id": tenant,
        "rule_version": "dup-exact@1",
        "evidence_ids": [tenant],
        "score": "0.9",
        "raised_at": "2026-01-01T00:00:00Z",
    }


def test_legal_boundary_records_round_trip_through_json() -> None:
    invoice = InvoiceRegistration.model_validate_json(json.dumps(_invoice_json()))
    assert invoice.invoice_date == date(2026, 3, 1)
    assert InvoiceRegistration.model_validate_json(invoice.model_dump_json()) == invoice
    flag = FlagRecord.model_validate_json(json.dumps(_flag_json()))
    assert flag.raised_at == datetime(2026, 1, 1, tzinfo=UTC)
    assert FlagRecord.model_validate_json(flag.model_dump_json()) == flag
    payment = SyntheticFactory().payment("p", None, "1", date(2026, 1, 1))
    assert NormalizedPayment.model_validate_json(payment.model_dump_json()) == payment


@pytest.mark.parametrize(
    "value", [0, 1_700_000_000, "0", "1700000000", "2026-01-01T00:00:00", "20260101", True]
)
def test_business_dates_accept_dates_only(value: object) -> None:
    with pytest.raises(ValidationError):
        InvoiceRegistration.model_validate_json(
            json.dumps(_invoice_json() | {"invoice_date": value})
        )


def test_business_dates_refuse_a_datetime_from_python() -> None:
    body = InvoiceRegistration.model_validate_json(json.dumps(_invoice_json())).model_dump()
    with pytest.raises(ValidationError):
        InvoiceRegistration.model_validate(
            body | {"invoice_date": datetime(2026, 3, 1, tzinfo=UTC)}
        )


@pytest.mark.parametrize(
    "value", [0, 1_700_000_000, "0", "1700000000", "2026-01-01", "2026-01-01T00:00:00", True]
)
def test_timestamps_must_be_iso_with_a_utc_offset(value: object) -> None:
    with pytest.raises(ValidationError):
        FlagRecord.model_validate_json(json.dumps(_flag_json() | {"raised_at": value}))


def test_zero_offset_timestamp_strings_are_normalized_to_utc() -> None:
    flag = FlagRecord.model_validate_json(
        json.dumps(_flag_json() | {"raised_at": "2026-01-01T00:00:00+00:00"})
    )
    assert flag.raised_at.tzinfo is UTC


@pytest.mark.parametrize("value", [1, "true", "1", 1.0, False])
def test_simulated_marker_must_be_boolean_true(value: object) -> None:
    with pytest.raises(ValidationError):
        InvoiceRegistration.model_validate_json(json.dumps(_invoice_json() | {"simulated": value}))
    with pytest.raises(ValidationError):
        InvoiceRegistration.model_validate(_invoice_json() | {"simulated": value})


@pytest.mark.parametrize("value", [0.5, True, False, "NaN", "Infinity", "1e-1", " 0.5", "1.5", 2])
def test_score_rejects_floats_bools_and_non_plain_values(value: object) -> None:
    with pytest.raises(ValidationError):
        FlagRecord.model_validate(_flag_json() | {"score": value})


@pytest.mark.parametrize("value", [0, 1, "0", "0.75", "1.000"])
def test_score_accepts_exact_values(value: object) -> None:
    FlagRecord.model_validate_json(json.dumps(_flag_json() | {"score": value}))


def test_score_schema_advertises_only_accepted_forms() -> None:
    schema = FlagRecord.model_json_schema(mode="validation")["properties"]["score"]
    assert [option["type"] for option in schema["anyOf"]] == ["integer", "string"]
