"""Build synthetic UK Sanctions List files in the published 4.33.3 layout, for tests.

Every name here is a labelled synthetic designation; nothing comes from the real list.
"""

from dataclasses import dataclass, field
from pathlib import Path
from xml.sax.saxutils import escape

SCHEMA = (
    Path(__file__).parents[1] / "fixtures" / "screening" / "uksl" / "SanctionsListSchema-4.33.3.xsd"
)
_INDICATORS = (
    "AssetFreeze", "ArmsEmbargo", "TargetedArmsEmbargo", "CharteringOfShips",
    "ClosureOfRepresentativeOffices", "CrewServicingOfShipsAndAircraft", "Deflag",
    "PreventionOfBusinessArrangements", "ProhibitionOfPortEntry", "TravelBan",
    "PreventionOfCharteringOfShips", "PreventionOfCharteringOfShipsAndAircraft",
    "TechnicalAssistanceRelatedToAircraft", "TrustServicesSanctions",
    "DirectorDisqualificationSanction",
)  # fmt: skip


@dataclass(frozen=True)
class Designation:
    """One synthetic designation."""

    unique_id: str | None
    names: tuple[str, ...]
    kind: str = "Entity"
    designated: str | None = "01/03/2022"
    regime: str = "Synthetic Regime"
    non_latin: tuple[str, ...] = ()
    registration_numbers: tuple[str, ...] = ()
    postcodes: tuple[str, ...] = ()
    dobs: tuple[str, ...] = ()
    nationalities: tuple[str, ...] = ()


@dataclass
class ListFile:
    """A synthetic list file."""

    generated: str = "28/12/2026"
    designations: list[Designation] = field(default_factory=list)

    def xml(self) -> bytes:
        """Return the file's bytes."""
        parts = [
            '<?xml version="1.0" encoding="utf-8"?>\n',
            '<Designations xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">',
            f"<DateGenerated>{self.generated}</DateGenerated>",
        ]
        parts += [_designation(d) for d in self.designations]
        parts.append("</Designations>\n")
        return "".join(parts).encode("utf-8")


def _el(tag: str, value: str) -> str:
    return f"<{tag}>{escape(value)}</{tag}>"


def _designation(d: Designation) -> str:
    out = ["<Designation>", _el("LastUpdated", "01/12/2026")]
    if d.designated is not None:
        out.append(_el("DateDesignated", d.designated))
    if d.unique_id is not None:
        out.append(_el("UniqueID", d.unique_id))
    out.append("<Names>")
    for position, name in enumerate(d.names):
        kind = "Primary Name" if position == 0 else "Alias"
        out.append(f"<Name>{_el('Name6', name)}{_el('NameType', kind)}</Name>")
    out.append("</Names>")
    if d.non_latin:
        out.append("<NonLatinNames>")
        out += [f"<NonLatinName>{_el('NameNonLatinScript', n)}</NonLatinName>" for n in d.non_latin]
        out.append("</NonLatinNames>")
    out += [
        _el("RegimeName", d.regime), _el("IndividualEntityShip", d.kind),
        _el("DesignationSource", "UK"), "<SanctionsImposedIndicators>",
        *(_el(tag, "true" if tag == "AssetFreeze" else "false") for tag in _INDICATORS),
        "</SanctionsImposedIndicators>",
    ]  # fmt: skip
    if d.postcodes:
        out.append("<Addresses>")
        out += [f"<Address>{_el('AddressPostalCode', p)}</Address>" for p in d.postcodes]
        out.append("</Addresses>")
    if d.dobs or d.nationalities:
        out.append("<IndividualDetails><Individual>")
        if d.dobs:
            out.append("<DOBs>" + "".join(_el("DOB", b) for b in d.dobs) + "</DOBs>")
        if d.nationalities:
            out.append(
                "<Nationalities>"
                + "".join(_el("Nationality", n) for n in d.nationalities)
                + "</Nationalities>"
            )
        out.append("</Individual></IndividualDetails>")
    if d.registration_numbers:
        numbers = "".join(_el("BusinessRegistrationNumber", n) for n in d.registration_numbers)
        out.append(
            "<EntityDetails><Entity><BusinessRegistrationNumbers>"
            f"{numbers}</BusinessRegistrationNumbers></Entity></EntityDetails>"
        )
    out.append("</Designation>")
    return "".join(out)


def sample(generated: str = "28/12/2026") -> ListFile:
    """Return a small valid list: two entities and one individual."""
    return ListFile(
        generated,
        [
            Designation(
                "SYN0001", ("SYNTHETIC SANCTIONED TRADING LIMITED", "SYNTHETIC SANCTIONED TRADING"),
                registration_numbers=("01234567",), postcodes=("ZZ1 1ZZ",),
            ),
            Designation("SYN0002", ("SYNTHETIC EMBARGO HOLDINGS",), designated=None),
            Designation(
                "SYN0003", ("Synthetic Listed Person",), kind="Individual",
                dobs=("01/05/1970", "dd/mm/1971"), nationalities=("Syntheticland",),
                non_latin=("Синтетический",),
            ),
        ],
    )  # fmt: skip
