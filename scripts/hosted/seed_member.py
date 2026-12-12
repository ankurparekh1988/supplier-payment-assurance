"""Seed the sign-in check's test tenant and its one member, the campaign's second tenant,
and one queue smoke event, as the migrator.

Usage:
    python -m scripts.hosted.seed_member

Reads ``SPA_SEED_OID`` and ``SPA_SEED_TID`` (the member's Entra object and directory IDs)
and the ``SPA_MIGRATOR_DATABASE_*`` connection settings. Never prints either ID. Safe to
rerun: it touches only the test tenant, retires a member from an earlier run with a
different person or directory, and clears the tenant's sessions and challenges so each
check starts fresh.

The member is the tenant's admin (audit log) and its assurance analyst (cases and
decisions): one test person signs in for the whole hosted check, in a synthetic tenant.
Each run also queues one ``queue_smoke`` event, which no handler takes: the dispatcher
publishes it, the queue trigger starts the worker, and it fails until DEAD and is sent
to the poison queue.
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
QUEUE_SMOKE = "queue_smoke"
"""The smoke event's type; no handler is registered for it (``spa.jobs.HANDLERS``)."""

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
    "SELECT gen_random_uuid(), :tenant, :oid, :tid, 'MEMBER', r "
    "FROM unnest(ARRAY['admin', 'assurance_analyst']) AS r WHERE NOT EXISTS ("
    "SELECT 1 FROM spa.membership m WHERE m.tenant_id = :tenant AND m.subject_oid = :oid "
    "AND m.directory_tid = :tid AND m.role = r AND m.revoked_at IS NULL)",
    "DELETE FROM spa.step_up_challenge WHERE tenant_id = :tenant",
    "DELETE FROM spa.user_session WHERE tenant_id = :tenant",
    "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, actor_service) "
    "VALUES (gen_random_uuid(), :tenant, :smoke, "
    "'queue-smoke:' || to_char(clock_timestamp(), 'YYYYMMDDHH24MISSUS'), "
    "'SERVICE', 'hosted_seed')",
)


async def seed_member(connection: AsyncConnection, oid: UUID, tid: UUID) -> None:
    """Make ``oid`` in directory ``tid`` the test tenant's only live member, and queue a smoke.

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
        "smoke": QUEUE_SMOKE,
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
    print("Test member ready; one queue smoke event queued")


if __name__ == "__main__":
    asyncio.run(_main())
