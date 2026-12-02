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
from datetime import date
from decimal import Decimal
from functools import lru_cache
from typing import Final
from uuid import UUID

from spa.adapters.councils.leeds import HEADER, SPEC
from spa.app.normalize import (
    Accepted,
    Code,
    Field,
    MappingReviewRequiredError,
    Rejected,
    SupplierStatus,
)
from spa.domain.money import Money, MoneyError
from spa.domain.schemas import NormalizedPayment

VERSION: Final = "leeds-normalizer/1"

REDACTION_MARKERS: Final[frozenset[str]] = frozenset(
    {"REDACTED PERSONAL DATA", "REDACTED COMMERCIAL CONFIDENTIALITY"}
)
"""Exact publisher markers for a withheld beneficiary, after trimming: the only two
redaction-like values in the real September 2026 file (1,621 and 10 records), pinned
after reviewing them. Anything else redaction-like fails closed."""

MAX_TEXT: Final = 500
_AMOUNT = re.compile(r"-?[0-9]+(\.[0-9]+)?", re.ASCII)
_DATE = re.compile(r"([0-9]{2})/([0-9]{2})/([0-9]{4})", re.ASCII)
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


class _RejectError(Exception):
    def __init__(self, code: Code, field: Field | None = None) -> None:
        super().__init__(code.value)
        self.code = code
        self.field = field


def _text(value: str, field: Field) -> str | None:
    value = value.strip()
    if not value:
        return None
    if len(value) > MAX_TEXT:
        raise _RejectError(Code.TOO_LONG, field)
    return value


# Pure parses of a trimmed value, memoized: a month repeats few dates and many amounts,
# and Money and date are immutable. A failure is returned as its code, never cached
# as an exception. Bounded, so no file can grow them without limit.
@lru_cache(maxsize=8192)
def _parse_money(value: str) -> Money | Code | None:
    if not value:
        return None
    if not _AMOUNT.fullmatch(value):
        return Code.INVALID_FORMAT
    try:
        return Money(Decimal(value))
    except MoneyError:
        return Code.OUT_OF_RANGE


@lru_cache(maxsize=1024)
def _parse_date(value: str) -> date | Code:
    if not value:
        return Code.MISSING_VALUE
    shape = _DATE.fullmatch(value)
    if shape is None:
        return Code.INVALID_FORMAT
    day, month, year = (int(part) for part in shape.groups())
    try:
        return date(year, month, day)
    except ValueError:
        return Code.INVALID_FORMAT


def _money(value: str, field: Field) -> Money | None:
    parsed = _parse_money(value.strip())
    if isinstance(parsed, Code):
        raise _RejectError(parsed, field)
    return parsed


def _date(value: str) -> date:
    parsed = _parse_date(value.strip())
    if isinstance(parsed, Code):
        raise _RejectError(parsed, Field.PAYMENT_DATE)
    return parsed


def _card(value: str) -> bool:
    value = value.strip()
    if not value:
        raise _RejectError(Code.MISSING_VALUE, Field.CARD_PAYMENT)
    if value not in _CARD:
        raise _RejectError(Code.INVALID_VALUE, Field.CARD_PAYMENT)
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
        except _RejectError as rejected:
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
            raise _RejectError(Code.WRONG_FIELD_COUNT)
        if not "".join(fields).strip():  # every field empty after trimming
            raise _RejectError(Code.EMPTY_RECORD)
        # Header order: each carried field is checked where it appears.
        service_area = _text(fields[_SERVICE_AREA], Field.SERVICE_AREA)
        expense_type = _text(fields[_EXPENSE_TYPE], Field.EXPENSE_TYPE)
        purpose = _text(fields[_PURPOSE], Field.PURPOSE)
        payment_date = _date(fields[_PAYMENT_DATE])
        reference = _text(fields[_REFERENCE], Field.REFERENCE)
        vat = _money(fields[_VAT], Field.IRRECOVERABLE_VAT)
        amount = _money(fields[_AMOUNT_COLUMN], Field.AMOUNT)
        if amount is None:
            raise _RejectError(Code.MISSING_VALUE, Field.AMOUNT)
        name = _text(fields[_BENEFICIARY], Field.SUPPLIER_NAME)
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
