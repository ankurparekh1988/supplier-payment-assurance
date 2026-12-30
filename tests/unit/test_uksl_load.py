"""UK Sanctions List parsing and validation (SPA-17 AC1): schema path, fields, safety."""

from datetime import date

import pytest

from spa.adapters.uksl import SchemaUnreadableError, parse_file
from spa.app.sanctions import Invalid, ListInvalidError
from spa.domain.sanctions import EntryKind
from tests.unit.uksl_xml import SCHEMA, Designation, ListFile, sample

XSD = SCHEMA.read_bytes()


def test_a_valid_file_parses_against_its_published_schema() -> None:
    parsed = parse_file(sample().xml(), XSD)
    assert parsed.generated == date(2026, 12, 28)
    assert [e.unique_id for e in parsed.entries] == ["SYN0001", "SYN0002", "SYN0003"]
    company, undated, person = parsed.entries
    assert company.kind is EntryKind.ENTITY and company.designated_on == date(2022, 3, 1)
    assert company.names == ("SYNTHETIC SANCTIONED TRADING LIMITED", "SYNTHETIC SANCTIONED TRADING")
    assert (company.registration_numbers, company.postcodes) == (("01234567",), ("ZZ1 1ZZ",))
    assert undated.designated_on is None
    assert person.kind is EntryKind.INDIVIDUAL
    assert person.names == ("Synthetic Listed Person", "Синтетический")
    # A birth date with no month gives no month to corroborate with.
    assert (person.birth_months, person.nationalities) == (("1970-05",), ("Syntheticland",))
    assert parsed.names == 5


def test_field_only_validation_parses_the_same_file() -> None:
    assert parse_file(sample().xml(), None) == parse_file(sample().xml(), XSD)


def test_a_file_failing_its_published_schema_fails() -> None:
    broken = sample().xml().replace(b"<DesignationSource>UK</DesignationSource>", b"", 1)
    with pytest.raises(ListInvalidError) as failed:
        parse_file(broken, XSD)
    assert failed.value.reason is Invalid.SCHEMA
    assert failed.value.generated == date(2026, 12, 28)  # still readable, for the age rule
    parse_file(broken, None)  # field-only validation doesn't need that element


def test_an_unreadable_schema_is_an_operator_error_not_a_list_failure() -> None:
    with pytest.raises(SchemaUnreadableError):
        parse_file(sample().xml(), b"<not-a-schema/>")


@pytest.mark.parametrize("schema", [XSD, None])
def test_a_missing_unique_id_fails_on_either_path(schema: bytes | None) -> None:
    listed = sample()
    listed.designations.append(Designation(None, ("SYNTHETIC NO ID LTD",)))
    with pytest.raises(ListInvalidError) as failed:
        parse_file(listed.xml(), schema)
    assert failed.value.reason is Invalid.FIELDS


@pytest.mark.parametrize(
    ("change", "why"),
    [
        (lambda f: f.designations.append(Designation("SYN0001", ("SYNTHETIC REPEAT LTD",))),
         "a repeated Unique ID"),
        (lambda f: f.designations.append(Designation("SYN0009", ("SYN",), kind="Aircraft")),
         "an unknown entity type"),
        (lambda f: setattr(f, "generated", "2026-12-28"), "an unreadable DateGenerated"),
        (lambda f: f.designations.clear(), "no designations"),
    ],
)  # fmt: skip
def test_required_fields_are_checked_without_a_schema(change: object, why: str) -> None:
    listed = sample()
    change(listed)  # type: ignore[operator]
    with pytest.raises(ListInvalidError) as failed:
        parse_file(listed.xml(), None)
    assert failed.value.reason is Invalid.FIELDS, why


def test_a_truncated_file_is_not_xml() -> None:
    data = sample().xml()
    with pytest.raises(ListInvalidError) as failed:
        parse_file(data[: len(data) // 2], XSD)
    assert (failed.value.reason, failed.value.generated) == (Invalid.NOT_XML, None)


@pytest.mark.parametrize(
    "prologue",
    [
        b'<!DOCTYPE Designations [<!ENTITY x SYSTEM "file:///etc/passwd">]>',
        b'<!DOCTYPE Designations SYSTEM "http://example.invalid/list.dtd">',
        b'<!doctype Designations [<!ENTITY a "aaaaaaaaaa"><!ENTITY b "&a;&a;&a;&a;">]>',
    ],
)
def test_any_document_type_declaration_is_refused_unread(prologue: bytes) -> None:
    head = b'<?xml version="1.0" encoding="utf-8"?>\n'
    data = sample().xml().replace(head, head + prologue + b"\n", 1)
    with pytest.raises(ListInvalidError) as failed:
        parse_file(data, None)
    assert failed.value.reason is Invalid.DOCTYPE


def test_the_real_layout_round_trips_names_from_all_six_parts() -> None:
    data = (
        sample()
        .xml()
        .replace(
            b"<Name><Name6>Synthetic Listed Person</Name6>",
            b"<Name><Name1>Synthetic</Name1><Name2>Listed</Name2><Name6>Person</Name6>",
        )
    )
    person = parse_file(data, XSD).entries[2]
    assert person.names[0] == "Synthetic Listed Person"


def test_an_unreadable_date_designated_is_undated() -> None:
    listed = ListFile(
        "28/12/2026", [Designation("SYN0001", ("SYN A LTD",), designated="31/02/2022")]
    )
    assert parse_file(listed.xml(), XSD).entries[0].designated_on is None


def test_the_scrubbed_real_list_validates_against_its_published_schema() -> None:
    # Twenty designations of the 30 Dec 2026 list, every value replaced (see the scrubber).
    scrubbed = (SCHEMA.parent / "scrubbed-list.xml").read_bytes()
    parsed = parse_file(scrubbed, XSD)
    assert parsed.generated == date(2026, 12, 30) and parsed.names == 95
    kinds = [e.kind for e in parsed.entries]
    assert (kinds.count(EntryKind.INDIVIDUAL), kinds.count(EntryKind.ENTITY)) == (8, 8)
    assert kinds.count(EntryKind.SHIP) == 4
    assert all(n.startswith(("SCRUBBED-", "СКРАБ ")) for e in parsed.entries for n in e.names)
    assert parse_file(scrubbed, None) == parsed
