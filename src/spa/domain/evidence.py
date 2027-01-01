"""Sealed evidence: one released row, and the identity that proves it unchanged.

An evidence id is ``ev1:`` and the SHA-256 of the row's canonical JSON: sorted keys,
no whitespace, money as minor-unit integers, dates as ISO strings and text in NFC. The
same row always seals to the same id, and any change to a field, the provenance or the
class gives another, so a citation can be re-verified from the evidence alone.
"""

import hashlib
import json
import unicodedata
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from enum import StrEnum
from typing import Any
from uuid import UUID

PREFIX = "ev1:"


class EvidenceKind(StrEnum):
    """What a row of evidence is."""

    CASE = "case"
    MEMBER = "member"
    FLAG = "flag"
    CLAUSE = "clause"


BINDING_KEYS: dict[EvidenceKind, frozenset[str]] = {
    EvidenceKind.CASE: frozenset({"case_id", "revision_no"}),
    EvidenceKind.MEMBER: frozenset({"payment_id", "manifest_id", "record_number"}),
    EvidenceKind.FLAG: frozenset({"case_id", "revision_no", "pair_key"}),
    EvidenceKind.CLAUSE: frozenset({"rulebook_key", "version", "clause_id"}),
}
"""The keys naming each kind's immutable source, so it can be read again for audit."""


@dataclass(frozen=True, slots=True)
class Evidence:
    """One released row, sealed.

    Attributes:
        kind (EvidenceKind): Case header, member payment or flag.
        tenant_id (UUID): The tenant.
        case_id (UUID): The case.
        revision_no (int): The pinned revision.
        source_binding (Mapping[str, Any]): The immutable source (:data:`BINDING_KEYS`).
        fields (Mapping[str, Any]): The released field values.
        provenance (str): The row's provenance class.
        restricted_class (str): The pinned case class.
        evidence_id (str): ``ev1:`` and the SHA-256 of everything above.
    """

    kind: EvidenceKind
    tenant_id: UUID
    case_id: UUID
    revision_no: int
    source_binding: Mapping[str, Any]
    fields: Mapping[str, Any]
    provenance: str
    restricted_class: str
    evidence_id: str


def to_minor(amount: Decimal) -> int:
    """Money in minor units (pence), refusing a fraction of one.

    Args:
        amount (Decimal): Pounds, with at most two decimal places.

    Returns:
        int: Pence.

    Raises:
        ValueError: If the amount has a fraction of a penny.
    """
    pence = amount * 100
    if pence != pence.to_integral_value():
        raise ValueError("money must be whole pence")
    return int(pence)


def _canonical(value: Any) -> Any:
    if value is None or isinstance(value, bool | int):
        return value
    if isinstance(value, str):
        return unicodedata.normalize("NFC", value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, Mapping):
        return {str(k): _canonical(v) for k, v in value.items()}
    if isinstance(value, Sequence):
        return [_canonical(v) for v in value]
    # Floats and decimals have more than one spelling: money is sealed as minor units.
    raise TypeError(f"no canonical form for {type(value).__name__}")


def canonical_json(value: Any) -> str:
    """The one JSON spelling of ``value``.

    Args:
        value (Any): Nested mappings, sequences, strings, integers, dates, UUIDs or None.

    Returns:
        str: Sorted keys, no whitespace, NFC text.

    Raises:
        TypeError: For a float, a Decimal or any other value without one spelling.
    """
    return json.dumps(_canonical(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def seal(  # the sealed content, field by field, so nothing is left out by accident
    kind: EvidenceKind,
    tenant_id: UUID,
    case_id: UUID,
    revision_no: int,
    source_binding: Mapping[str, Any],
    fields: Mapping[str, Any],
    provenance: str,
    restricted_class: str,
) -> str:
    """The evidence id of this content.

    Returns:
        str: ``ev1:`` and 64 hex digits.
    """
    content = {
        "kind": kind.value,
        "tenant_id": tenant_id,
        "case_id": case_id,
        "revision_no": revision_no,
        "source_binding": source_binding,
        "fields": fields,
        "provenance": provenance,
        "restricted_class": restricted_class,
    }
    return PREFIX + hashlib.sha256(canonical_json(content).encode()).hexdigest()


def sealed(
    kind: EvidenceKind,
    tenant_id: UUID,
    case_id: UUID,
    revision_no: int,
    source_binding: Mapping[str, Any],
    fields: Mapping[str, Any],
    provenance: str,
    restricted_class: str,
) -> Evidence:
    """Build and seal one row of evidence.

    Returns:
        Evidence: The row, with its id.

    Raises:
        ValueError: If the source binding doesn't name the kind's immutable source.
    """
    if set(source_binding) != BINDING_KEYS[kind]:
        raise ValueError("the source binding must name exactly the kind's source keys")
    args = (kind, tenant_id, case_id, revision_no, source_binding, fields, provenance,
            restricted_class)  # fmt: skip
    return Evidence(*args, evidence_id=seal(*args))


def verify(evidence: Evidence) -> bool:
    """Whether the evidence still seals to its id.

    Args:
        evidence (Evidence): The row.

    Returns:
        bool: True only if nothing changed since it was sealed.
    """
    try:
        found = seal(
            evidence.kind, evidence.tenant_id, evidence.case_id, evidence.revision_no,
            evidence.source_binding, evidence.fields, evidence.provenance,
            evidence.restricted_class,
        )  # fmt: skip
    except TypeError:
        return False
    return found == evidence.evidence_id
