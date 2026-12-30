"""Parse one UK Sanctions List XML file into dated entries (SPA-17).

The parser never resolves entities, loads a DTD or touches the network, and refuses
any document type declaration outright. When the file's published XSD is given it
must validate against it; the required fields are checked either way (the XSD itself
makes Unique ID optional). A file that fails either check raises
:class:`ListInvalidError` with its DateGenerated when that much was readable, so a
stale failure can be told from a newer one.
"""

import re
from datetime import date
from typing import Final

from lxml import etree

from spa.app.sanctions import Invalid, ListInvalidError, ParsedList
from spa.domain.sanctions import Entry, EntryKind

_KINDS: Final = {"individual": EntryKind.INDIVIDUAL, "entity": EntryKind.ENTITY,
                 "ship": EntryKind.SHIP}  # fmt: skip
_DATE = re.compile(r"^(\d{2})/(\d{2})/(\d{4})$")
_BIRTH = re.compile(r"^(?:\d{2}|dd)/(\d{2})/(\d{4})$", re.IGNORECASE)


class SchemaUnreadableError(Exception):
    """The given schema file isn't a usable XSD (an operator error, not a list failure)."""


def _parser() -> etree.XMLParser:
    return etree.XMLParser(
        resolve_entities=False, no_network=True, load_dtd=False, huge_tree=False,
        remove_blank_text=True,
    )  # fmt: skip


def schema(data: bytes) -> etree.XMLSchema:
    """Read a published XSD with the same secure parser.

    Args:
        data (bytes): The XSD.

    Returns:
        etree.XMLSchema: The schema.

    Raises:
        SchemaUnreadableError: Not a readable XSD.
    """
    try:
        return etree.XMLSchema(etree.fromstring(data, _parser()))
    except (etree.XMLSyntaxError, etree.XMLSchemaParseError) as exc:
        raise SchemaUnreadableError from exc


def _day(text: str | None) -> date | None:
    found = _DATE.match((text or "").strip())
    if found is None:
        return None
    day, month, year = (int(g) for g in found.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return None


def _texts(element: etree._Element, tag: str) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for child in element.iter(tag):
        value = " ".join((child.text or "").split())
        if value:
            seen[value] = None
    return tuple(seen)


def _names(designation: etree._Element) -> tuple[str, ...]:
    seen: dict[str, None] = {}
    for name in designation.iter("Name"):
        parts = (" ".join((name.findtext(f"Name{i}") or "").split()) for i in range(1, 7))
        full = " ".join(p for p in parts if p)
        if full:
            seen[full] = None
    for value in _texts(designation, "NameNonLatinScript"):
        seen[value] = None
    return tuple(seen)


def _birth_months(designation: etree._Element) -> tuple[str, ...]:
    months: dict[str, None] = {}
    for value in _texts(designation, "DOB"):
        found = _BIRTH.match(value)
        if found and 1 <= int(found.group(1)) <= 12:
            months[f"{found.group(2)}-{found.group(1)}"] = None
    return tuple(months)


def _entry(designation: etree._Element) -> Entry | None:
    unique_id = " ".join((designation.findtext("UniqueID") or "").split())
    kind = _KINDS.get((designation.findtext("IndividualEntityShip") or "").strip().lower())
    regime = " ".join((designation.findtext("RegimeName") or "").split())
    names = _names(designation)
    if not unique_id or kind is None or not regime or not names:
        return None
    return Entry(
        unique_id, kind, regime, _day(designation.findtext("DateDesignated")), names,
        _texts(designation, "BusinessRegistrationNumber"),
        _texts(designation, "AddressPostalCode"), _birth_months(designation),
        _texts(designation, "Nationality"),
    )  # fmt: skip


def parse_file(data: bytes, schema_data: bytes | None) -> ParsedList:
    """Parse a file against its published XSD's bytes, or fields only for None.

    Args:
        data (bytes): The file.
        schema_data (bytes | None): The XSD.

    Returns:
        ParsedList: The dated entries.

    Raises:
        SchemaUnreadableError: The XSD isn't readable (nothing about the file).
    """
    return parse(data, schema(schema_data) if schema_data is not None else None)


def parse(data: bytes, published: etree.XMLSchema | None) -> ParsedList:
    """Parse and validate one list file.

    Args:
        data (bytes): The file as downloaded.
        published (etree.XMLSchema | None): Its published XSD; None for field-only
            validation.

    Returns:
        ParsedList: The dated entries.

    Raises:
        ListInvalidError: Not well-formed XML, a document type declaration, failing
            its schema, or a missing or duplicate required field.
    """
    if b"<!DOCTYPE" in data[:4096].upper():
        raise ListInvalidError(Invalid.DOCTYPE)
    try:
        tree = etree.fromstring(data, _parser()).getroottree()
    except etree.XMLSyntaxError as exc:
        raise ListInvalidError(Invalid.NOT_XML) from exc
    if tree.docinfo.doctype or tree.docinfo.internalDTD is not None:
        raise ListInvalidError(Invalid.DOCTYPE)
    root = tree.getroot()
    generated = _day(root.findtext("DateGenerated")) if root.tag == "Designations" else None
    if published is not None and not published.validate(tree):
        raise ListInvalidError(Invalid.SCHEMA, generated)
    designations = root.findall("Designation")
    if generated is None or not designations:
        raise ListInvalidError(Invalid.FIELDS, generated)
    entries: dict[str, Entry] = {}
    for designation in designations:
        entry = _entry(designation)
        if entry is None or entry.unique_id in entries:
            raise ListInvalidError(Invalid.FIELDS, generated)
        entries[entry.unique_id] = entry
    ordered = tuple(entries[k] for k in sorted(entries))
    return ParsedList(generated, ordered, sum(len(e.names) for e in ordered))
