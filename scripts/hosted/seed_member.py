"""Seed the sign-in check's test tenant and one admin member, and the campaign's second
tenant, as the migrator.

Usage:
    python -m scripts.hosted.seed_member

Reads ``SPA_SEED_OID`` and ``SPA_SEED_TID`` (the member's Entra object and directory IDs)
and the ``SPA_MIGRATOR_DATABASE_*`` connection settings. Never prints either ID. Safe to
rerun: it touches only the test tenant, retires a member from an earlier run with a
different person or directory, and clears the tenant's sessions and challenges so each
check starts fresh.
"""

import asyncio
import os
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db.auth import database_target
from spa.settings import MigratorSettings

TEST_TENANT = UUID("00000000-0000-4000-8000-00000000a9a9")
ISOLATION_TENANT = UUID("00000000-0000-4000-8000-00000000b9b9")
"""The campaign's second tenant (``spa.jobs.CAMPAIGN_TENANTS``): active, with no members."""

# The migrator owns these tables and is one of the roles the tenant policy names, so with
# the test tenant selected it writes that tenant's rows under forced row-level security.
_STATEMENTS = (
    "SELECT set_config('app.tenant_id', :tenant, true)",
    "INSERT INTO spa.tenant (id, status) VALUES (:tenant, 'ACTIVE'), (:isolation, 'ACTIVE') "
    "ON CONFLICT DO NOTHING",
    "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
    "VALUES (:tenant, :oid, 'MEMBER') ON CONFLICT DO NOTHING",
    "UPDATE spa.membership SET revoked_at = now() WHERE tenant_id = :tenant "
    "AND revoked_at IS NULL AND (subject_oid <> :oid OR directory_tid <> :tid)",
    "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, role) "
    "SELECT gen_random_uuid(), :tenant, :oid, :tid, 'MEMBER', 'admin' WHERE NOT EXISTS ("
    "SELECT 1 FROM spa.membership WHERE tenant_id = :tenant AND subject_oid = :oid "
    "AND directory_tid = :tid AND role = 'admin' AND revoked_at IS NULL)",
    "DELETE FROM spa.step_up_challenge WHERE tenant_id = :tenant",
    "DELETE FROM spa.user_session WHERE tenant_id = :tenant",
)


async def seed_member(connection: AsyncConnection, oid: UUID, tid: UUID) -> None:
    """Make ``oid`` in directory ``tid`` the test tenant's only live admin member.

    Args:
        connection (AsyncConnection): The migrator's connection, inside a transaction.
        oid (UUID): The member's Entra object ID.
        tid (UUID): The member's directory (tenant) ID.
    """
    params = {
        "tenant": str(TEST_TENANT),
        "isolation": str(ISOLATION_TENANT),
        "oid": str(oid),
        "tid": str(tid),
    }
    for statement in _STATEMENTS:
        await connection.execute(text(statement), params)


async def _main() -> None:
    oid, tid = UUID(os.environ["SPA_SEED_OID"]), UUID(os.environ["SPA_SEED_TID"])
    settings = MigratorSettings()
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        engine = create_async_engine(
            target.url, connect_args=dict(target.connect_args), poolclass=NullPool
        )
        try:
            async with engine.begin() as connection:
                await seed_member(connection, oid, tid)
        finally:
            await engine.dispose()
    print("Test member ready")


if __name__ == "__main__":
    asyncio.run(_main())
