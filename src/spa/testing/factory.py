"""Deterministic synthetic records for tests and local seeding.

Every record uses a fixture ID, so the same seed always produces the same data, and
lanes can refer to fixtures by stable keys. Names are generated and fictional.
"""

import random
from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from spa.domain.ids import fixture_id
from spa.domain.money import Money
from spa.domain.schemas import InvoiceRegistration, NormalizedPayment

TEST_TENANT = "brackenford-test"

_PREFIXES = ("Ashby", "Calder", "Fenwick", "Harrow", "Marlow", "Thorne", "Wexley", "Yarrow")
_SUFFIXES = ("Facilities", "Supplies", "Consulting", "Services", "Logistics", "Works")


@dataclass(frozen=True)
class SyntheticSupplier:
    """A fictional supplier.

    Attributes:
        id (UUID): Fixture ID.
        name (str): Generated company name, e.g. ``Harrow Logistics Ltd``.
    """

    id: UUID
    name: str


class SyntheticFactory:
    """Build fictional suppliers, payments and invoices for one tenant.

    Attributes:
        tenant (str): Tenant slug the fixture IDs are scoped to.
        tenant_id (UUID): The tenant's fixture ID.
    """

    def __init__(self, tenant: str = TEST_TENANT, seed: int = 0) -> None:
        """Create a factory.

        Args:
            tenant (str): Tenant slug.
            seed (int): Seed for the generated values. Same seed, same records.
        """
        self.tenant = tenant
        self.tenant_id = fixture_id(tenant, "tenant", tenant)
        self._seed = seed

    def supplier(self, key: str) -> SyntheticSupplier:
        """Return the fictional supplier for ``key``.

        Args:
            key (str): Stable key, e.g. ``s1``.

        Returns:
            SyntheticSupplier: The same supplier for the same tenant and key.
        """
        # Names derive from the key, not shared state, so they don't depend on call order.
        # The key is part of the name so two suppliers can never share one.
        pick = random.Random(f"{self.tenant}:{key}")  # noqa: S311 - test data
        name = f"{pick.choice(_PREFIXES)} {pick.choice(_SUFFIXES)} {key.upper()} Ltd"
        return SyntheticSupplier(fixture_id(self.tenant, "supplier", key), name)

    def payment(
        self,
        key: str,
        supplier: SyntheticSupplier | None,
        amount: str,
        paid_on: date,
        reference: str | None = None,
    ) -> NormalizedPayment:
        """Return a normalized payment.

        Args:
            key (str): Stable key for the payment.
            supplier (SyntheticSupplier | None): Payee, or None for a redacted row.
            amount (str): Amount in pounds, e.g. ``"1250.00"``; negative for a credit.
            paid_on (date): Payment date.
            reference (str | None): Optional transaction reference.

        Returns:
            NormalizedPayment: The validated record.
        """
        return NormalizedPayment(
            tenant_id=self.tenant_id,
            source_manifest_id=fixture_id(self.tenant, "manifest", "synthetic"),
            source_row_ref=key,
            supplier_name=supplier.name if supplier else None,
            amount=Money(amount),
            amount_basis="as_published",
            payment_date=paid_on,
            reference=reference,
        )

    def payments(self, count: int, start: date, supplier_count: int = 5) -> list[NormalizedPayment]:
        """Return ``count`` random but reproducible payments.

        Args:
            count (int): Number of payments.
            start (date): Earliest payment date; payments span the following 90 days.
            supplier_count (int): How many distinct suppliers to spread them over.

        Returns:
            list[NormalizedPayment]: The payments, in key order.
        """
        suppliers = [self.supplier(f"s{i}") for i in range(supplier_count)]
        result = []
        for i in range(count):
            # Each payment draws from its own key's generator, so p3 is the same record
            # however many times or in whatever order payments are requested.
            rng = random.Random(f"{self._seed}:{self.tenant}:p{i}")  # noqa: S311 - test data
            pence = rng.randint(500_00, 50_000_00)
            result.append(
                self.payment(
                    key=f"p{i}",
                    supplier=rng.choice(suppliers),
                    amount=f"{pence // 100}.{pence % 100:02d}",
                    paid_on=start + timedelta(days=rng.randint(0, 89)),
                    reference=f"TX-{i:05d}",
                )
            )
        return result

    def invoice(
        self, supplier: SyntheticSupplier, number: str, amount: str, dated: date
    ) -> InvoiceRegistration:
        """Return a simulated invoice registration.

        Args:
            supplier (SyntheticSupplier): Issuing supplier.
            number (str): Invoice number.
            amount (str): Amount in pounds.
            dated (date): Invoice date.

        Returns:
            InvoiceRegistration: The validated request body.
        """
        return InvoiceRegistration(
            simulated=True,
            supplier_id=supplier.id,
            invoice_number=number,
            amount=Money(amount),
            invoice_date=dated,
        )
