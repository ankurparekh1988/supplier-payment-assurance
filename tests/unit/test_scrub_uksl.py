"""The list scrubber: structure kept, every value replaced, leaks refused."""

import pytest
from scripts.screening.scrub_uksl import scrub

from spa.adapters.uksl import parse_file
from spa.domain.sanctions import EntryKind
from tests.unit.uksl_xml import SCHEMA, sample

XSD = SCHEMA.read_bytes()


def test_the_scrubbed_list_keeps_its_shape_and_drops_every_value() -> None:
    source = sample().xml()
    scrubbed = scrub(source, XSD)
    before, after = parse_file(source, XSD), parse_file(scrubbed, XSD)
    # Picked per kind, people first.
    shape = sorted((e.kind.value, len(e.names)) for e in before.entries)
    assert sorted((e.kind.value, len(e.names)) for e in after.entries) == shape
    assert after.generated == before.generated
    for gone in (
        "SYNTHETIC SANCTIONED TRADING",
        "Synthetic Listed Person",
        "01234567",
        "Syntheticland",
        "Синтетический",
        "Synthetic Regime\x3c",
    ):
        assert gone.encode() not in scrubbed, gone  # fmt: skip
    person = next(e for e in after.entries if e.kind is EntryKind.INDIVIDUAL)
    assert person.names[0].startswith("SCRUBBED-") and person.names[1].startswith("СКРАБ ")
    assert b"<DOB>dd/mm/" in scrubbed  # a birth date's shape survives, its digits don't
    company = next(e for e in after.entries if e.registration_numbers)
    assert company.postcodes == ("ZZ1 1ZZ",) and company.registration_numbers != ("01234567",)


def test_a_source_value_outside_the_values_stops_the_scrub() -> None:
    source = (
        sample()
        .xml()
        .replace(b"<Designation>", b"<Designation><!-- SYNTHETIC EMBARGO HOLDINGS -->", 1)
    )
    with pytest.raises(ValueError, match="survived the scrub"):
        scrub(source, XSD)
