"""Print one case ID of the campaign's second tenant, for the harness's isolation check.

Usage:
    python -m scripts.hosted.foreign_case

Reads the ``SPA_MIGRATOR_DATABASE_*`` connection settings. The harness then asks for this
case with the test tenant selected and expects 404: a real case ID from another tenant,
not only a tenant the person isn't a member of. Read-only; the ID is synthetic.
"""

import asyncio
import sys
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from scripts.hosted.seed_member import ISOLATION_TENANT
from spa.db.auth import database_target
from spa.settings import MigratorSettings

# The migrator is one of the roles the tenant policy names; case tables also want an
# authenticated mode, and service work is the one that fits a job.
_CONTEXT = (
    "SELECT set_config('app.tenant_id', :tenant, true), "
    "set_config('app.auth_mode', 'service', true)"
)
_FIRST = "SELECT id FROM spa.review_case ORDER BY created_at, id LIMIT 1"


async def first_case(connection: AsyncConnection, tenant: UUID) -> UUID | None:
    """Return the tenant's earliest case, read under its row-level security.

    Args:
        connection (AsyncConnection): The migrator's connection, inside a transaction.
        tenant (UUID): The tenant to read.

    Returns:
        UUID | None: The case ID, or None when the tenant has no cases.
    """
    await connection.execute(text(_CONTEXT), {"tenant": str(tenant)})
    found = (await connection.execute(text(_FIRST))).scalar_one_or_none()
    return None if found is None else UUID(str(found))


async def _main() -> int:
    settings = MigratorSettings()
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        engine = create_async_engine(
            target.url, connect_args=dict(target.connect_args), poolclass=NullPool
        )
        try:
            async with engine.begin() as connection:
                case = await first_case(connection, ISOLATION_TENANT)
        finally:
            await engine.dispose()
    if case is None:
        print("The second tenant has no cases: run the campaign first")
        return 1
    print(f"Another tenant's case, for the harness: {case}")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(_main()))
