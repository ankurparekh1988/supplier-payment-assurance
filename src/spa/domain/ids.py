"""Typed identifiers and deterministic fixture IDs."""

import secrets
import time
from typing import NewType
from uuid import UUID, uuid4, uuid5

TenantId = NewType("TenantId", UUID)
SupplierId = NewType("SupplierId", UUID)
PaymentId = NewType("PaymentId", UUID)
InvoiceId = NewType("InvoiceId", UUID)
CaseId = NewType("CaseId", UUID)
InvestigationId = NewType("InvestigationId", UUID)

# Fixed root for every fixture namespace. Changing it changes every fixture ID.
FIXTURE_ROOT = UUID("6f1c2b4e-8d3a-5f7e-9a1b-2c3d4e5f6a7b")


def new_id() -> UUID:
    """Return a new random identifier for a persisted record."""
    return uuid4()


def new_epoch() -> UUID:
    """Return a new window epoch: a UUID version 7, ordered by its creation time.

    Returns:
        UUID: 48 bits of Unix milliseconds, then version, variant and 74 random bits.
    """
    milliseconds = time.time_ns() // 1_000_000
    random = int.from_bytes(secrets.token_bytes(10), "big")
    value = (milliseconds & (1 << 48) - 1) << 80 | random & ((1 << 80) - 1)
    value = value & ~(0xF << 76) | 0x7 << 76  # version 7
    value = value & ~(0x3 << 62) | 0x2 << 62  # RFC 4122 variant
    return UUID(int=value)


def tenant_namespace(tenant_slug: str) -> UUID:
    """Return the fixture namespace for a tenant.

    Args:
        tenant_slug (str): Stable tenant key, e.g. ``brackenford-test``.

    Returns:
        UUID: A UUIDv5 namespace unique to that tenant.

    Raises:
        ValueError: If the slug contains ":", which would make IDs ambiguous.
    """
    if ":" in tenant_slug:
        raise ValueError("tenant slug must not contain ':'")
    return uuid5(FIXTURE_ROOT, f"tenant:{tenant_slug}")


def fixture_id(tenant_slug: str, kind: str, key: str) -> UUID:
    """Return a deterministic identifier for a synthetic fixture record.

    The same inputs always give the same ID, so every test lane can refer to the
    same fixtures, and records from different tenants can't collide.

    Args:
        tenant_slug (str): Stable tenant key.
        kind (str): Record kind, e.g. ``supplier``.
        key (str): Stable key within that kind.

    Returns:
        UUID: A UUIDv5 identifier.

    Raises:
        ValueError: If ``kind`` contains ":". (``key`` may, since it comes last.)
    """
    if ":" in kind:
        raise ValueError("fixture kind must not contain ':'")
    return uuid5(tenant_namespace(tenant_slug), f"{kind}:{key}")
