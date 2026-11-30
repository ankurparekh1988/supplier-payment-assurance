"""Validated boundary records for payments, flags and simulated invoices.

These are immutable Pydantic models that reject unknown fields, so raw source or
request dictionaries never travel past the boundary unvalidated.
"""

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
)

from spa.domain.dates import require_utc
from spa.domain.money import GbpAmount

_FROZEN = ConfigDict(frozen=True, extra="forbid", str_strip_whitespace=True)

ShortText = Annotated[str, StringConstraints(min_length=1, max_length=500)]
UtcTimestamp = Annotated[datetime, AfterValidator(require_utc)]


def _no_float(value: object) -> object:
    """Reject floats so scores, like money, stay exact (JSON fractions arrive as floats)."""
    if isinstance(value, float):
        raise ValueError("score must be a string or integer, not a float")
    return value


Score = Annotated[Decimal, BeforeValidator(_no_float), Field(ge=0, le=1)]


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
    payment_date: date
    expense_type: ShortText | None = None
    reference: ShortText | None = None

    @property
    def is_redacted(self) -> bool:
        """Return whether the publisher withheld the supplier's name."""
        return self.supplier_name is None


class FlagRecord(BaseModel):
    """A detector's flag on one or more payments (FR-6).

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

    simulated: Literal[True]
    supplier_id: UUID
    invoice_number: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    amount: GbpAmount
    invoice_date: date
    document_ref: UUID | None = None
