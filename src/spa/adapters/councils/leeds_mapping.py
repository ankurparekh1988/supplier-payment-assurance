"""How one Leeds spending record becomes a payment or a rejection (``leeds-normalizer/1``).

Pure: no I/O, no clock, no logging. Each staged record, exactly as published, gives
exactly one outcome. Values are trimmed of surrounding whitespace and otherwise kept as
published; nothing is guessed. The first failure decides a rejection: the record's width,
then an empty record, then each carried field in header order, each field's checks in
the order missing, format, range, allowed value, length.

A blank or redacted beneficiary is still a payment, never a supplier. Only exact,
reviewed publisher markers count as redacted; any other value that looks like a
redaction stops the whole version for mapping review, so a real name is never silently
withheld and a marker is never silently treated as a name.
"""

import re
from collections.abc import Sequence
from typing import Final
from uuid import UUID

from spa.adapters.councils.leeds import HEADER, SPEC
from spa.adapters.councils.parsing import ParseError, day_month_year, optional_money, optional_text
from spa.app.normalize import (
    Accepted,
    Code,
    Field,
    MappingReviewRequiredError,
    Rejected,
    SupplierStatus,
)
from spa.domain.schemas import NormalizedPayment

VERSION: Final = "leeds-normalizer/1"

REDACTION_MARKERS: Final[frozenset[str]] = frozenset(
    {"REDACTED PERSONAL DATA", "REDACTED COMMERCIAL CONFIDENTIALITY"}
)
"""Exact publisher markers for a withheld beneficiary, after trimming: the only two
redaction-like values in the real September 2026 file (1,621 and 10 records), pinned
after reviewing them. Anything else redaction-like fails closed."""

_REDACTION_LIKE = re.compile(r"redact", re.IGNORECASE)
_CARD: Final = {"Yes": True, "No": False}

_COLUMN = {name: index for index, name in enumerate(HEADER)}
_SERVICE_AREA = _COLUMN["Service Division Label"]
_EXPENSE_TYPE = _COLUMN["Category Internal Name"]
_PURPOSE = _COLUMN["Purpose"]
_PAYMENT_DATE = _COLUMN["Payment Date"]
_REFERENCE = _COLUMN["Transaction Number"]
_VAT = _COLUMN["Irrecoverable VAT Amount"]
_AMOUNT_COLUMN = _COLUMN["Amount"]
_BENEFICIARY = _COLUMN["Beneficiary Name"]
_CARD_COLUMN = _COLUMN["Procurement Card"]


def _card(value: str) -> bool:
    # Leeds publishes the flag on every row, as Yes or No only (checked on the real file).
    value = value.strip()
    if not value:
        raise ParseError(Code.MISSING_VALUE, Field.CARD_PAYMENT)
    if value not in _CARD:
        raise ParseError(Code.INVALID_VALUE, Field.CARD_PAYMENT)
    return _CARD[value]


class LeedsMapping:
    """The Leeds ``leeds/1`` layout mapped into the common payment schema."""

    source = SPEC.source
    version = VERSION

    def __init__(self, markers: frozenset[str] = REDACTION_MARKERS) -> None:
        """Choose the publisher's redaction markers.

        Args:
            markers (frozenset[str]): Exact trimmed values that mean "withheld".
        """
        self._markers = markers

    def review_needed(self, records: Sequence[tuple[str, ...]]) -> int:
        """Count beneficiaries that look like a redaction but aren't a pinned marker.

        Args:
            records (Sequence[tuple[str, ...]]): The staged records' fields.

        Returns:
            int: How many; anything above zero stops the version for review.
        """
        count = 0
        for fields in records:
            if len(fields) != len(HEADER):
                continue
            name = fields[_BENEFICIARY].strip()
            if name and name not in self._markers and _REDACTION_LIKE.search(name):
                count += 1
        return count

    def map(
        self,
        fields: tuple[str, ...],
        record_number: int,
        line_number: int,
        tenant_id: UUID,
        manifest_id: UUID,
    ) -> Accepted | Rejected:
        """Map one staged record.

        Args:
            fields (tuple[str, ...]): The record exactly as published.
            record_number (int): Its logical record number.
            line_number (int): The physical line it starts on.
            tenant_id (UUID): The tenant.
            manifest_id (UUID): Its version.

        Returns:
            Accepted | Rejected: Exactly one outcome.

        Raises:
            MappingReviewRequiredError: A redaction-like name that isn't a pinned marker.
        """
        try:
            return self._accept(fields, record_number, line_number, tenant_id, manifest_id)
        except ParseError as rejected:
            return Rejected(record_number, line_number, rejected.code, rejected.field)

    def _accept(
        self,
        fields: tuple[str, ...],
        record_number: int,
        line_number: int,
        tenant_id: UUID,
        manifest_id: UUID,
    ) -> Accepted:
        if len(fields) != len(HEADER):
            raise ParseError(Code.WRONG_FIELD_COUNT)
        if not "".join(fields).strip():  # every field empty after trimming
            raise ParseError(Code.EMPTY_RECORD)
        # Header order: each carried field is checked where it appears.
        service_area = optional_text(fields[_SERVICE_AREA], Field.SERVICE_AREA)
        expense_type = optional_text(fields[_EXPENSE_TYPE], Field.EXPENSE_TYPE)
        purpose = optional_text(fields[_PURPOSE], Field.PURPOSE)
        payment_date = day_month_year(fields[_PAYMENT_DATE], Field.PAYMENT_DATE)
        reference = optional_text(fields[_REFERENCE], Field.REFERENCE)
        vat = optional_money(fields[_VAT], Field.IRRECOVERABLE_VAT)
        amount = optional_money(fields[_AMOUNT_COLUMN], Field.AMOUNT)
        if amount is None:
            raise ParseError(Code.MISSING_VALUE, Field.AMOUNT)
        name = optional_text(fields[_BENEFICIARY], Field.SUPPLIER_NAME)
        card = _card(fields[_CARD_COLUMN])
        if name is None:
            status = SupplierStatus.BLANK
        elif name in self._markers:
            status, name = SupplierStatus.REDACTED, None
        elif _REDACTION_LIKE.search(name):
            raise MappingReviewRequiredError
        else:
            status = SupplierStatus.NAMED
        payment = NormalizedPayment(
            tenant_id=tenant_id,
            source_manifest_id=manifest_id,
            source_row_ref=str(record_number),
            supplier_name=name,
            amount=amount,
            amount_basis="as_published",
            payment_date=payment_date,
            expense_type=expense_type,
            reference=reference,
        )
        return Accepted(
            record_number=record_number,
            line_number=line_number,
            payment=payment,
            supplier_status=status,
            irrecoverable_vat=vat,
            card_payment=card,
            service_area=service_area,
            purpose=purpose,
        )
