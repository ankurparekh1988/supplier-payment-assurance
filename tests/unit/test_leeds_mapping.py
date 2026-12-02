"""The Leeds mapping, record by record (pure; R31-M01)."""

from datetime import date
from decimal import Decimal
from uuid import UUID

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from spa.adapters.councils.leeds import HEADER
from spa.adapters.councils.leeds_mapping import LeedsMapping
from spa.app.ingest import Record
from spa.app.normalize import (
    Accepted,
    Code,
    Field,
    MappingReviewRequiredError,
    Rejected,
    SupplierStatus,
    Version,
    classify,
    source_fingerprint,
)
from tests.ingest_fixtures import MARKER, row

TENANT = UUID("00000000-0000-4000-8000-000000000001")
MANIFEST = UUID("00000000-0000-4000-8000-000000000002")
MAPPING = LeedsMapping(frozenset({"REDACTED"}))
COLUMN = {name: index for index, name in enumerate(HEADER)}


def _record(**changes: str) -> tuple[str, ...]:
    fields = row(1)
    for name, value in changes.items():
        fields[COLUMN[name]] = value
    return tuple(fields)


def _map(fields: tuple[str, ...], mapping: LeedsMapping = MAPPING) -> Accepted | Rejected:
    return mapping.map(fields, 7, 9, TENANT, MANIFEST)


def _accepted(**changes: str) -> Accepted:
    outcome = _map(_record(**changes))
    assert isinstance(outcome, Accepted), outcome
    return outcome


def _rejected(fields: tuple[str, ...]) -> tuple[Code, Field | None]:
    outcome = _map(fields)
    assert isinstance(outcome, Rejected), outcome
    assert (outcome.record_number, outcome.line_number) == (7, 9)
    return outcome.code, outcome.field


def test_a_record_becomes_a_payment_in_the_common_schema() -> None:
    accepted = _accepted()
    payment = accepted.payment
    assert (accepted.record_number, accepted.line_number) == (7, 9)
    assert (payment.tenant_id, payment.source_manifest_id, payment.source_row_ref) == (
        TENANT,
        MANIFEST,
        "7",
    )
    assert (payment.supplier_name, accepted.supplier_status) == (MARKER, SupplierStatus.NAMED)
    assert (payment.amount.amount, payment.amount_basis) == (Decimal("1250.00"), "as_published")
    assert payment.payment_date == date(2026, 9, 2)
    assert (payment.expense_type, payment.reference) == ("Third Party Payments?", "2609-00001")
    assert accepted.irrecoverable_vat is not None
    assert accepted.irrecoverable_vat.amount == Decimal("0.00")
    assert (accepted.card_payment, accepted.service_area, accepted.purpose) == (
        False,
        "Synthetic Division",
        "Synthetic purpose",
    )


@pytest.mark.parametrize(
    ("published", "amount"),
    [
        ("-982410.00", "-982410.00"),  # a credit stays negative
        ("0", "0.00"),
        ("-0.00", "0.00"),  # never -0.00
        ("-0.004", "0.00"),
        ("1.005", "1.00"),  # half-even
        ("1.015", "1.02"),
        ("2.675", "2.68"),
        ("12.3456", "12.35"),  # published precision is allowed, then rounded
        ("999999999999.99", "999999999999.99"),
        (" 5258.90 ", "5258.90"),  # surrounding whitespace trimmed
    ],
)
def test_amounts_are_exact_and_rounded_half_even(published: str, amount: str) -> None:
    assert str(_accepted(Amount=published).payment.amount) == amount


@pytest.mark.parametrize(
    "published",
    ["12,00", "£12", "1e3", "+5", "- 5", "12.", ".5", "1_000", "١٢", "NaN", "Infinity", "0x10"],
)
def test_malformed_amounts_are_refused(published: str) -> None:
    assert _rejected(_record(Amount=published)) == (Code.INVALID_FORMAT, Field.AMOUNT)


@pytest.mark.parametrize("published", ["999999999999.995", "1000000000000", "-1000000000000"])
def test_amounts_at_a_trillion_after_rounding_are_out_of_range(published: str) -> None:
    assert _rejected(_record(Amount=published)) == (Code.OUT_OF_RANGE, Field.AMOUNT)


@pytest.mark.parametrize("published", ["", "   "])
def test_a_missing_amount_is_refused(published: str) -> None:
    assert _rejected(_record(Amount=published)) == (Code.MISSING_VALUE, Field.AMOUNT)


@pytest.mark.parametrize(
    "published",
    [
        "2/9/2026",
        "02/9/2026",
        "2026-09-02",
        "02-09-2026",
        "31/02/2026",
        "02/13/2026",
        "02/09/26",
        "02/09/2026 00:00",
        "\uff10\uff10/09/2026",
    ],
)
def test_dates_need_the_exact_published_shape_and_a_real_day(published: str) -> None:
    assert _rejected(_record(**{"Payment Date": published})) == (
        Code.INVALID_FORMAT,
        Field.PAYMENT_DATE,
    )


def test_dates_are_trimmed_and_kept_apart_from_the_period() -> None:
    accepted = _accepted(**{"Payment Date": " 31/07/2026 "})
    assert accepted.payment.payment_date == date(2026, 7, 31)


def test_a_missing_date_is_refused() -> None:
    assert _rejected(_record(**{"Payment Date": ""})) == (Code.MISSING_VALUE, Field.PAYMENT_DATE)


@pytest.mark.parametrize(("published", "card"), [("Yes", True), ("No", False), (" Yes ", True)])
def test_the_card_flag_is_yes_or_no(published: str, card: bool) -> None:
    assert _accepted(**{"Procurement Card": published}).card_payment is card


@pytest.mark.parametrize(
    ("published", "code"),
    [("", Code.MISSING_VALUE), ("yes", Code.INVALID_VALUE), ("Y", Code.INVALID_VALUE)],
)
def test_any_other_card_flag_is_refused(published: str, code: Code) -> None:
    assert _rejected(_record(**{"Procurement Card": published})) == (code, Field.CARD_PAYMENT)


def test_vat_is_optional_but_must_be_valid() -> None:
    assert _accepted(**{"Irrecoverable VAT Amount": ""}).irrecoverable_vat is None
    assert _rejected(_record(**{"Irrecoverable VAT Amount": "n/a"})) == (
        Code.INVALID_FORMAT,
        Field.IRRECOVERABLE_VAT,
    )
    assert _rejected(_record(**{"Irrecoverable VAT Amount": "1000000000000"})) == (
        Code.OUT_OF_RANGE,
        Field.IRRECOVERABLE_VAT,
    )


@pytest.mark.parametrize(
    ("published", "status", "name"),
    [
        ("", SupplierStatus.BLANK, None),
        ("   ", SupplierStatus.BLANK, None),
        ("REDACTED", SupplierStatus.REDACTED, None),
        (" REDACTED ", SupplierStatus.REDACTED, None),
        ("  O'Brien  &  Sons ltd. ", SupplierStatus.NAMED, "O'Brien  &  Sons ltd."),
    ],
)
def test_names_are_trimmed_only_and_absent_ones_are_still_payments(
    published: str, status: SupplierStatus, name: str | None
) -> None:
    accepted = _accepted(**{"Beneficiary Name": published})
    assert (accepted.supplier_status, accepted.payment.supplier_name) == (status, name)
    assert accepted.payment.is_redacted is (status is not SupplierStatus.NAMED)


@pytest.mark.parametrize(
    "published", ["Redacted", "xxxxREDACTEDxxxx", "Redaction Services Ltd", "REDACTED - personal"]
)
def test_a_redaction_like_name_that_isn_t_a_pinned_marker_stops_for_review(
    published: str,
) -> None:
    with pytest.raises(MappingReviewRequiredError) as caught:
        _map(_record(**{"Beneficiary Name": published}))
    assert published not in str(caught.value)
    assert MAPPING.review_needed([_record(**{"Beneficiary Name": published})]) == 1


def test_only_the_reviewed_leeds_markers_are_pinned() -> None:
    production = LeedsMapping()
    for marker in ("REDACTED PERSONAL DATA", " REDACTED COMMERCIAL CONFIDENTIALITY "):
        outcome = _map(_record(**{"Beneficiary Name": marker}), production)
        assert isinstance(outcome, Accepted)
        assert outcome.supplier_status is SupplierStatus.REDACTED
    for other in ("REDACTED", "Redacted Personal Data", "REDACTED PERSONAL DATA X"):
        with pytest.raises(MappingReviewRequiredError):
            _map(_record(**{"Beneficiary Name": other}), production)


@pytest.mark.parametrize(
    ("column", "field"),
    [
        ("Service Division Label", Field.SERVICE_AREA),
        ("Category Internal Name", Field.EXPENSE_TYPE),
        ("Purpose", Field.PURPOSE),
        ("Transaction Number", Field.REFERENCE),
        ("Beneficiary Name", Field.SUPPLIER_NAME),
    ],
)
def test_carried_text_is_bounded_at_500_characters(column: str, field: Field) -> None:
    _accepted(**{column: "x" * 500})
    assert _rejected(_record(**{column: "x" * 501})) == (Code.TOO_LONG, field)


def test_windows_1252_text_is_kept_as_published() -> None:
    accepted = _accepted(Purpose="Council\u2019s caf\u00e9 \u2013 \u00a3 fees")
    assert accepted.purpose == "Council\u2019s caf\u00e9 \u2013 \u00a3 fees"


@pytest.mark.parametrize(
    ("fields", "expected"),
    [
        # Width first, whatever else is wrong.
        (("a", "b"), (Code.WRONG_FIELD_COUNT, None)),
        ((), (Code.WRONG_FIELD_COUNT, None)),
        ((*_record(Amount="x"), "extra"), (Code.WRONG_FIELD_COUNT, None)),
        # Then an empty record.
        (("",) * 15, (Code.EMPTY_RECORD, None)),
        ((" ",) * 15, (Code.EMPTY_RECORD, None)),
        # Then fields in header order: service area before the date and the amount.
        (
            _record(**{"Service Division Label": "x" * 501, "Payment Date": "x"}),
            (Code.TOO_LONG, Field.SERVICE_AREA),
        ),
        (
            _record(**{"Payment Date": "x", "Amount": "x"}),
            (Code.INVALID_FORMAT, Field.PAYMENT_DATE),
        ),
        (
            _record(**{"Irrecoverable VAT Amount": "x", "Amount": ""}),
            (Code.INVALID_FORMAT, Field.IRRECOVERABLE_VAT),
        ),
        (_record(**{"Amount": "", "Procurement Card": "x"}), (Code.MISSING_VALUE, Field.AMOUNT)),
        (
            _record(**{"Beneficiary Name": "x" * 501, "Procurement Card": ""}),
            (Code.TOO_LONG, Field.SUPPLIER_NAME),
        ),
    ],
)
def test_the_first_failure_decides(
    fields: tuple[str, ...], expected: tuple[Code, Field | None]
) -> None:
    assert _rejected(fields) == expected


def test_repeated_transaction_numbers_are_both_payments() -> None:
    first = _map(_record())
    second = MAPPING.map(_record(), 8, 10, TENANT, MANIFEST)
    assert isinstance(first, Accepted) and isinstance(second, Accepted)
    assert first.payment.reference == second.payment.reference


# --- The whole version ---

VERSION = Version(TENANT, MANIFEST, "leeds-spending", date(2026, 9, 1), "a" * 64, 0)


def test_review_stops_the_whole_version_before_anything_is_produced() -> None:
    records = [Record(1, 2, _record()), Record(2, 3, _record(**{"Beneficiary Name": "Redacted"}))]
    with pytest.raises(MappingReviewRequiredError) as caught:
        classify(MAPPING, VERSION, records)
    assert caught.value.count == 1


_field = st.text(alphabet=st.sampled_from(list("0123456789/.,-+ aYesNoRDCT£")), max_size=14)


@settings(max_examples=300, deadline=None)
@given(st.lists(st.lists(_field, min_size=0, max_size=17), max_size=25))
def test_every_record_gets_exactly_one_outcome(raw: list[list[str]]) -> None:
    records = [Record(n, n + 1, tuple(fields)) for n, fields in enumerate(raw, 1)]
    mapping = LeedsMapping(frozenset({"REDACTED"}))
    try:
        outcomes = classify(mapping, VERSION, records)
    except MappingReviewRequiredError:
        return
    numbers = sorted(
        [a.record_number for a in outcomes.accepted] + [r.record_number for r in outcomes.rejected]
    )
    assert numbers == list(range(1, len(records) + 1))
    assert outcomes.normalizer == "leeds-normalizer/1"


# --- The rejection fingerprint is provenance, not content ---


def test_the_fingerprint_is_a_stable_provenance_identity() -> None:
    base = (TENANT, "leeds-spending", date(2026, 9, 1), "a" * 64, 7)
    fingerprint = source_fingerprint(*base)
    assert fingerprint == source_fingerprint(*base)
    assert len(fingerprint) == 64 and set(fingerprint) <= set("0123456789abcdef")
    changed = {
        source_fingerprint(TENANT, "leeds-spending", date(2026, 9, 1), "a" * 64, 8),
        source_fingerprint(TENANT, "leeds-spending", date(2026, 8, 1), "a" * 64, 7),
        source_fingerprint(TENANT, "leeds-spending", date(2026, 9, 1), "b" * 64, 7),
        source_fingerprint(MANIFEST, "leeds-spending", date(2026, 9, 1), "a" * 64, 7),
        source_fingerprint(TENANT, "leeds-spendin", date(2026, 9, 1), "a" * 64, 7),
    }
    assert fingerprint not in changed and len(changed) == 5
