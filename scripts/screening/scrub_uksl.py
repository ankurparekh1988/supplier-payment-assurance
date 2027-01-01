"""Scrub a downloaded UK Sanctions List into a small fixture before any of it is committed.

Usage:
    python -m scripts.screening.scrub_uksl SOURCE.xml SCHEMA.xsd TARGET.xml

A few designations of each kind are picked to cover as many of the file's fields and
birth-date shapes as possible. Their structure is kept; every value is replaced except
an allowlist of enumerations (name types, entity kinds, sanction flags, genders, script
names). Names become numbered synthetic names, identifiers synthetic identifiers, and
any other text a placeholder, so a field the list adds later never leaks through. The
result must validate against the published schema, and no replaced source value may
appear outside the values themselves (attributes, comments, text between elements), or
nothing is written.
"""

import re
import sys
from pathlib import Path

from lxml import etree

PER_KIND = {"Individual": 8, "Entity": 8, "Ship": 4}
KEEP = frozenset(
    {
        "NameType", "AliasStrength", "IndividualEntityShip", "DesignationSource",
        "SanctionsImposed", "Gender", "NonLatinScriptType", "NonLatinScriptLanguage",
        "AssetFreeze", "ArmsEmbargo", "TargetedArmsEmbargo", "CharteringOfShips",
        "ClosureOfRepresentativeOffices", "CrewServicingOfShipsAndAircraft", "Deflag",
        "PreventionOfBusinessArrangements", "ProhibitionOfPortEntry", "TravelBan",
        "PreventionOfCharteringOfShips", "PreventionOfCharteringOfShipsAndAircraft",
        "TechnicalAssistanceRelatedToAircraft", "TrustServicesSanctions",
        "DirectorDisqualificationSanction", "DateGenerated",
    }
)  # fmt: skip
NAME = re.compile(r"Name[1-6]")


def _parser() -> etree.XMLParser:
    return etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False,
        remove_blank_text=True,
    )  # fmt: skip


def _features(designation: etree._Element) -> set[str]:
    found = {e.tag for e in designation.iter() if isinstance(e.tag, str)}
    for dob in designation.iter("DOB"):
        found.add("DOB:" + re.sub(r"[a-z]", "a", re.sub(r"\d", "9", dob.text or "")))
    return found


def pick(designations: list[etree._Element]) -> list[etree._Element]:
    """Pick, per kind, the designations adding the most unseen fields (first wins ties)."""
    chosen: list[etree._Element] = []
    for kind, wanted in PER_KIND.items():
        pool = [d for d in designations if d.findtext("IndividualEntityShip") == kind]
        seen: set[str] = set()
        for _ in range(min(wanted, len(pool))):
            best = max(pool, key=lambda d: len(_features(d) - seen))
            pool.remove(best)
            seen |= _features(best)
            chosen.append(best)
    return chosen


def _dob(value: str, n: int) -> str:
    parts = value.split("/")
    out = []
    for i, part in enumerate(parts):
        if not part.isdigit():
            out.append(part)  # "dd", "mm": the shape is kept
        elif len(part) == 4:
            out.append(str(1950 + n % 50))
        else:
            out.append(f"{1 + n % 28:02d}" if i == 0 and len(parts) == 3 else f"{1 + n % 12:02d}")
    return "/".join(out)


def _value(tag: str, d: int, n: int, regimes: dict[str, str], text: str) -> str:
    if tag in {"LastUpdated", "DateDesignated"}:
        return f"{1 + (d + n) % 28:02d}/{1 + d % 12:02d}/{2010 + d % 15}"
    replaced = {
        "UniqueID": f"SCR{d:04d}",
        "OFSIGroupID": str(90000 + d),
        "UNReferenceNumber": f"SYN.{d:03d}",
        "RegimeName": regimes.setdefault(text, f"Synthetic Regime {len(regimes) + 1}"),
        "NameNonLatinScript": f"СКРАБ {d:03d}-{n}",
        "DOB": _dob(text, d + n),
        "BusinessRegistrationNumber": f"SYN{d:04d}{n}",
        "PassportNumber": f"SYNP{d:04d}{n}",
        "NationalIdentifierNumber": f"SYNN{d:04d}{n}",
        "IMONumber": f"9{d:05d}{n}",
        "TonnageOfShip": str(1000 + d),
        "LengthOfShip": str(100 + d),
        "AddressPostalCode": "ZZ1 1ZZ",
        "PhoneNumber": "+44 0000 000000",
        "EmailAddress": "scrubbed@example.invalid",
        "Website": "https://example.invalid",
    }
    if tag in replaced:
        return replaced[tag]
    if NAME.fullmatch(tag):
        return f"SCRUBBED-{d:03d}-{n}-{tag[-1]}"
    return f"Synthetic {tag}"


def scrub(source: bytes, schema: bytes) -> bytes:
    """Return the scrubbed fixture's bytes.

    Args:
        source (bytes): The downloaded list.
        schema (bytes): Its published schema.

    Returns:
        bytes: A schema-valid fixture with every non-allowlisted value replaced.

    Raises:
        ValueError: The result fails the schema, or a source value survived.
    """
    root = etree.fromstring(source, _parser())
    chosen = pick(list(root.iter("Designation")))
    for designation in list(root.iter("Designation")):
        if designation not in chosen:
            root.remove(designation)
    regimes: dict[str, str] = {}
    replaced: set[str] = set()
    for d, designation in enumerate(chosen, start=1):
        counters: dict[str, int] = {}
        for element in designation.iter():
            if not isinstance(element.tag, str) or len(element) or not (element.text or "").strip():
                continue
            if element.tag in KEEP:
                continue
            n = counters[element.tag] = counters.get(element.tag, 0) + 1
            replaced.add(element.text.strip())
            element.text = _value(element.tag, d, n, regimes, element.text.strip())
    out: bytes = etree.tostring(root, xml_declaration=True, encoding="utf-8", pretty_print=True)
    published = etree.XMLSchema(etree.fromstring(schema, _parser()))
    if not published.validate(etree.fromstring(out, _parser())):
        first = published.error_log[0]
        raise ValueError(f"the scrubbed list fails its schema: line {first.line}: {first.message}")
    # Every value is now generated or allowlisted; anything else (attributes, comments,
    # text between elements) must hold no source value.
    rest = etree.fromstring(out, _parser())
    for element in rest.iter():
        if isinstance(element.tag, str) and not len(element):
            element.text = None
    text = etree.tostring(rest, encoding="unicode")
    leaked = [v for v in replaced if len(v) >= 4 and v in text]
    if leaked:
        raise ValueError(f"{len(leaked)} source values survived the scrub")
    return out


def main(argv: list[str]) -> int:
    """Scrub SOURCE into TARGET.

    Args:
        argv (list[str]): SOURCE.xml SCHEMA.xsd TARGET.xml.

    Returns:
        int: 0 when written, 2 on bad usage.
    """
    if len(argv) != 3:
        print(__doc__)
        return 2
    source, schema, target = (Path(a) for a in argv)
    target.write_bytes(scrub(source.read_bytes(), schema.read_bytes()))
    print(f"wrote {target}: {sum(PER_KIND.values())} designations at most")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
