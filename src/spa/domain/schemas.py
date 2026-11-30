"""Validated boundary records for payments, flags and simulated invoices.

These are immutable Pydantic models that reject unknown fields, so raw source or
request dictionaries never travel past the boundary unvalidated.
"""

import re
from datetime import date, datetime
from decimal import Decimal
from typing import Annotated, Literal
from uuid import UUID

from pydantic import (
    AfterValidator,
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    StringConstraints,
    WithJsonSchema,
)

from spa.domain.dates import require_utc
from spa.domain.money import GbpAmount

_FROZEN = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

ShortText = Annotated[str, StringConstraints(min_length=1, max_length=500)]

# Pydantic's lax mode would turn 0 into 1970-01-01, a midnight datetime into a date and 1
# into True. These narrow pre-checks keep each field to its one intended form without
# switching the whole model to strict mode (which would refuse JSON UUID strings).
_ISO_DATE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_SCORE_TEXT = r"^(0(\.[0-9]+)?|1(\.0+)?)$"


def _business_date(value: object) -> object:
    """Accept a ``date`` (not a datetime) or a ``YYYY-MM-DD`` string only."""
    if isinstance(value, datetime):
        raise ValueError("expected a date, not a timestamp")
    if isinstance(value, date):
        return value
    if isinstance(value, str) and _ISO_DATE.fullmatch(value):
        return date.fromisoformat(value)
    raise ValueError("date must be YYYY-MM-DD")


def _timestamp(value: object) -> object:
    """Accept a ``datetime`` or an ISO 8601 string; never a number of seconds."""
    if isinstance(value, datetime):
        return value
    if isinstance(value, str):
        try:
            return datetime.fromisoformat(value)
        except ValueError:
            raise ValueError("timestamp must be ISO 8601 with a UTC offset") from None
    raise ValueError("timestamp must be ISO 8601 with a UTC offset")


def _exact_score(value: object) -> object:
    """Accept an int, a Decimal or a plain decimal string; never a float or bool."""
    if isinstance(value, bool | float):
        raise ValueError("score must be a string or integer, not a float or boolean")
    if isinstance(value, str) and not re.fullmatch(_SCORE_TEXT, value):
        raise ValueError("score must be a decimal between 0 and 1, e.g. 0.75")
    return value


def _literal_true(value: object) -> object:
    """Accept the boolean ``True`` only: not 1, "true" or another truthy value."""
    if value is not True:
        raise ValueError("must be true")
    return value


BusinessDate = Annotated[date, BeforeValidator(_business_date)]
UtcTimestamp = Annotated[datetime, BeforeValidator(_timestamp), AfterValidator(require_utc)]
Score = Annotated[
    Decimal,
    BeforeValidator(_exact_score),
    Field(ge=0, le=1, allow_inf_nan=False),
    WithJsonSchema(
        {
            "anyOf": [
                {"type": "integer", "minimum": 0, "maximum": 1},
                {"type": "string", "pattern": _SCORE_TEXT},
            ]
        },
        mode="validation",
    ),
]
SimulatedMarker = Annotated[Literal[True], BeforeValidator(_literal_true)]


class NormalizedPayment(BaseModel):
    """One published council payment in the common schema (FR-2).

    Attributes:
        tenant_id (UUID): Tenant the payment belongs to.
        source_manifest_id (UUID): Download it came from.
        source_row_ref (str): Row identity in the source file.
        supplier_name (str | None): Name as published, or None when the publisher
            redacted it. A redacted row never resolves to a supplier.
        amount (Money): Amount as published; negative for a credit.
        amount_basis (Literal["net", "gross", "as_published"]): What the publisher's
            amount includes.
        payment_date (date): The publisher's payment date.
        expense_type (str | None): Publisher's expense or purpose category.
        reference (str | None): Transaction or invoice reference, if published.
    """

    model_config = _FROZEN

    tenant_id: UUID
    source_manifest_id: UUID
    source_row_ref: ShortText
    supplier_name: ShortText | None
    amount: GbpAmount
    amount_basis: Literal["net", "gross", "as_published"]
    payment_date: BusinessDate
    expense_type: ShortText | None = None
    reference: ShortText | None = None

    @property
    def is_redacted(self) -> bool:
        """Return whether the publisher withheld the supplier's name."""
        return self.supplier_name is None


class FlagRecord(BaseModel):
    """A detector's flag on one or more payments (FR-6).

    This is the initial shape only: persisted evaluation provenance and tenant evidence
    authorization are accepted with the detector PRs.

    Attributes:
        tenant_id (UUID): Tenant the flag belongs to.
        rule_version (str): Rule or model version that raised it, e.g. ``dup-exact@1``.
        evidence_ids (tuple[UUID, ...]): Records the flag relies on; at least one.
        score (Decimal): Rule severity or model score in [0, 1]; never a probability of
            wrongdoing.
        raised_at (datetime): UTC time the flag was raised.
    """

    model_config = _FROZEN

    tenant_id: UUID
    rule_version: Annotated[str, StringConstraints(pattern=r"^[a-z0-9-]+@\d+$")]
    evidence_ids: tuple[UUID, ...] = Field(min_length=1)
    score: Score
    raised_at: UtcTimestamp


class InvoiceRegistration(BaseModel):
    """A request to register a simulated invoice (FR-21).

    The tenant and registrant come from the authenticated principal, never from this
    body; the idempotency key arrives in a header.

    Attributes:
        simulated (Literal[True]): Must be True: this system never holds real invoices.
        supplier_id (UUID): Supplier the invoice is from.
        invoice_number (str): Supplier's invoice number.
        amount (Money): Invoice amount in GBP.
        invoice_date (date): Date printed on the invoice.
        document_ref (UUID | None): Uploaded original, if registered from a PDF.
    """

    model_config = _FROZEN

    simulated: SimulatedMarker
    supplier_id: UUID
    invoice_number: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    amount: GbpAmount
    invoice_date: BusinessDate
    document_ref: UUID | None = None
