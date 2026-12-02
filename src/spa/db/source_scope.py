"""Shared steps for work on one tenant's source and month, as the worker.

Ingestion, staging retention and normalization all run inside the selected tenant's
service context, serialize on the same (tenant, source, period) advisory lock, recheck
the tenant's status once their locks are held, and judge deadlines by the database's
wall clock. These are those steps, in one place, so every store takes them alike.
Transactions, lock order and error handling stay with each store.
"""

import hashlib
from datetime import date, datetime
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.ingest import TenantInactiveError
from spa.db import context

_LOCK_PERIOD = text("SELECT pg_advisory_xact_lock(:key)")
_TENANT_ACTIVE = text("SELECT status = 'ACTIVE' FROM spa.tenant WHERE id = :tenant_id")
_BEFORE = text("SELECT clock_timestamp() < :at")


def advisory_key(tenant_id: UUID, source: str, period: date) -> int:
    """Return a stable 64-bit lock key for one tenant, source and period.

    Length-prefixed parts, so no two different triples share an encoding. A hash
    collision would only serialize two unrelated runs; the constraints still decide.

    Args:
        tenant_id (UUID): The tenant.
        source (str): The source key.
        period (date): The period.

    Returns:
        int: A signed 64-bit key for ``pg_advisory_xact_lock``.
    """
    digest = hashlib.sha256()
    for part in (str(tenant_id), source, period.isoformat()):
        encoded = part.encode("utf-8")
        digest.update(len(encoded).to_bytes(4, "big") + encoded)
    return int.from_bytes(digest.digest()[:8], "big", signed=True)


async def use_tenant(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Select the tenant for this transaction, as the service.

    Args:
        connection (AsyncConnection): The transaction.
        tenant_id (UUID): The tenant.
    """
    await context.apply(connection, context.TenantContext(tenant_id, context.AuthMode.SERVICE))


async def lock_period(
    connection: AsyncConnection, tenant_id: UUID, source: str, period: date
) -> None:
    """Take the period's advisory lock until the transaction ends.

    Args:
        connection (AsyncConnection): The transaction.
        tenant_id (UUID): The tenant.
        source (str): The source key.
        period (date): The period.
    """
    await connection.execute(_LOCK_PERIOD, {"key": advisory_key(tenant_id, source, period)})


async def require_active(connection: AsyncConnection, tenant_id: UUID) -> None:
    """Refuse unless the tenant is ACTIVE now.

    Without a lock on the tenant row this narrows a concurrent suspension but doesn't
    exclude it.

    Args:
        connection (AsyncConnection): The transaction.
        tenant_id (UUID): The tenant.

    Raises:
        TenantInactiveError: The tenant isn't ACTIVE.
    """
    active = (await connection.execute(_TENANT_ACTIVE, {"tenant_id": tenant_id})).scalar()
    if not active:
        raise TenantInactiveError


async def before(connection: AsyncConnection, at: datetime) -> bool:
    """Say whether the database's wall clock is still before a deadline.

    ``clock_timestamp()``, in a statement of its own: ``now()`` is fixed when the
    transaction starts, and a lock wait can carry it past the deadline.

    Args:
        connection (AsyncConnection): The transaction.
        at (datetime): The deadline.

    Returns:
        bool: True while the clock is before it.
    """
    return bool((await connection.execute(_BEFORE, {"at": at})).scalar_one())
