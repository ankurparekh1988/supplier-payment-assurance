"""Tenant isolation, cross-tenant writes and the dispatcher's metadata-only reach.

Every assertion runs as a real login role. A denial is told apart from an empty
result: permission errors are SQLSTATE 42501, and "no rows" is asserted separately.
"""

from functools import partial

import pytest

from spa.db.context import AuthMode, TenantContext
from tests.integration.db.seed import AUDIT_B, OUTBOX_A, OUTBOX_B, TENANT_A, TENANT_B, TENANT_TABLES
from tests.integration.db.support import (
    Cluster,
    expect_error,
    require_database,
    rows,
    transaction,
)

require_database()
pytestmark = pytest.mark.integration

DENIED = "42501"
A = TenantContext(TENANT_A, AuthMode.MEMBER, perm_screening=True)
READABLE = {
    # spa_app reads outbox metadata columns for admin recovery (SPA-05).
    "spa_app": {
        "engagement",
        "membership_subject",
        "membership",
        "audit_event",
        "outbox",
        "processed_event",
    },
    "spa_worker": {
        "engagement",
        "membership_subject",
        "membership",
        "audit_event",
        "outbox",
        "processed_event",
        "poison_obligation",
        "import_run",
        "source_manifest",
        "raw_row",
    },
}
TENANT_ROLES = ["spa_app", "spa_worker", "spa_migrator"]


def _readable(role: str) -> set[str]:
    return set(TENANT_TABLES) if role == "spa_migrator" else READABLE[role]


@pytest.mark.parametrize("role", TENANT_ROLES)
async def test_unset_tenant_sees_nothing(cluster: Cluster, role: str) -> None:
    async with transaction(cluster, role) as connection:
        for table in sorted(_readable(role)):
            assert await rows(connection, f"SELECT 1 FROM spa.{table}") == [], table


@pytest.mark.parametrize("role", TENANT_ROLES)
async def test_a_tenant_sees_only_its_own_rows(cluster: Cluster, role: str) -> None:
    async with transaction(cluster, role, A) as connection:
        seen = set()
        for table in sorted(_readable(role)):
            tenants = await rows(connection, f"SELECT DISTINCT tenant_id FROM spa.{table}")
            seen |= {t for (t,) in tenants}
        assert seen == {TENANT_A}


@pytest.mark.parametrize("role", ["spa_app", "spa_worker"])
async def test_tables_without_a_grant_are_denied(cluster: Cluster, role: str) -> None:
    async with transaction(cluster, role, A) as connection:
        for table in sorted(set(TENANT_TABLES) - READABLE[role]):
            await expect_error(partial(rows, connection, f"SELECT 1 FROM spa.{table}"), DENIED)


@pytest.mark.parametrize("role", ["spa_app", "spa_worker"])
async def test_writes_into_another_tenant_are_refused(cluster: Cluster, role: str) -> None:
    async with transaction(cluster, role, A) as connection:
        await expect_error(
            lambda: rows(
                connection,
                "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, "
                "actor_service) VALUES (gen_random_uuid(), :b, 'x', 'cross', 'SERVICE', 'svc')",
                b=TENANT_B,
            ),
            DENIED,
            "row-level security",
        )
        await expect_error(
            lambda: rows(
                connection,
                "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, "
                "object_type, outcome) VALUES (:b, 'SYSTEM', 'x', 'x', 'x', 'FAILED')",
                b=TENANT_B,
            ),
            DENIED,
            "row-level security",
        )
        for statement in (
            "UPDATE spa.membership SET role = role",
            "DELETE FROM spa.membership",
            "DELETE FROM spa.audit_event",
        ):
            await expect_error(partial(rows, connection, statement), DENIED)


@pytest.mark.parametrize("role", ["spa_app", "spa_worker"])
async def test_inserts_without_a_tenant_are_refused(cluster: Cluster, role: str) -> None:
    async with transaction(cluster, role) as connection:
        await expect_error(
            lambda: rows(
                connection,
                "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, "
                "actor_service) VALUES (gen_random_uuid(), :a, 'x', 'unset', 'SERVICE', 'svc')",
                a=TENANT_A,
            ),
            DENIED,
            "row-level security",
        )


async def test_owner_cannot_reach_or_move_rows_across_tenants(cluster: Cluster) -> None:
    # The owner is bound by forced RLS like everyone else.
    async with transaction(cluster, "spa_migrator", A) as connection:
        assert (
            await rows(
                connection,
                "UPDATE spa.outbox SET failure_count = 1 WHERE id = :b RETURNING 1",
                b=OUTBOX_B,
            )
            == []
        )
        assert (
            await rows(
                connection,
                "DELETE FROM spa.processed_event WHERE tenant_id = :b RETURNING 1",
                b=TENANT_B,
            )
            == []
        )
        await expect_error(
            lambda: rows(
                connection,
                "UPDATE spa.outbox SET tenant_id = :b WHERE id = :a",
                a=OUTBOX_A,
                b=TENANT_B,
            ),
            DENIED,
            "row-level security",
        )


async def test_dispatcher_reads_metadata_across_tenants(cluster: Cluster) -> None:
    # Intentionally cross-tenant, even with no tenant selected (architecture 5.4).
    async with transaction(cluster, "spa_dispatcher") as connection:
        found = await rows(
            connection,
            "SELECT id, tenant_id, event_type, dedup_key, status, lease_gen, replay_count "
            "FROM spa.outbox ORDER BY id",
        )
        assert {(r[0], r[1]) for r in found} == {(OUTBOX_A, TENANT_A), (OUTBOX_B, TENANT_B)}
        assert await rows(connection, "SELECT dedup_key FROM spa.processed_event") == [("a-1",)]
        assert len(await rows(connection, "SELECT id, status FROM spa.tenant")) == 3
        assert len(await rows(connection, "SELECT published_at FROM spa.poison_obligation")) == 1


@pytest.mark.parametrize(
    "query",
    [
        "SELECT * FROM spa.outbox",
        "SELECT actor_oid FROM spa.outbox",
        "SELECT actor_directory_tid FROM spa.outbox",
        "SELECT subject_id FROM spa.outbox",
        "SELECT actor_service FROM spa.outbox",
        "SELECT replayed_by FROM spa.outbox",
        "SELECT outbox_id FROM spa.processed_event",
        "SELECT created_at FROM spa.tenant",
        "SELECT 1 FROM spa.membership",
        "SELECT 1 FROM spa.membership_subject",
        "SELECT 1 FROM spa.engagement",
        "SELECT 1 FROM spa.audit_event",
        "SELECT * FROM auth.my_memberships()",
    ],
)
async def test_dispatcher_is_denied_everything_else(cluster: Cluster, query: str) -> None:
    async with transaction(cluster, "spa_dispatcher") as connection:
        await expect_error(lambda: rows(connection, query), DENIED)


async def test_dispatcher_updates_only_publication_columns(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_dispatcher") as connection:
        updated = await rows(
            connection,
            "UPDATE spa.outbox SET status = 'PUBLISHED', publish_count = publish_count + 1, "
            "last_published_at = clock_timestamp() WHERE id = :b "
            "AND status IN ('PENDING', 'PUBLISHED') RETURNING id",
            b=OUTBOX_B,
        )
        assert updated == [(OUTBOX_B,)]
        marked = await rows(
            connection,
            "UPDATE spa.poison_obligation SET published_at = clock_timestamp() "
            "WHERE outbox_id = :b AND replay_count = 0 RETURNING outbox_id",
            b=OUTBOX_B,
        )
        assert marked == [(OUTBOX_B,)]
        for statement in (
            "UPDATE spa.outbox SET lease_gen = lease_gen + 1",
            "UPDATE spa.outbox SET lease_owner = 'x', lease_until = now()",
            "UPDATE spa.outbox SET replay_count = 1",
            "UPDATE spa.outbox SET failure_count = 9",
            "UPDATE spa.outbox SET dedup_key = 'x'",
            "UPDATE spa.outbox SET tenant_id = tenant_id",
            "UPDATE spa.outbox SET outcome = 'unauthorized'",
            "UPDATE spa.poison_obligation SET replay_count = 1",
            "INSERT INTO spa.outbox (id) VALUES (gen_random_uuid())",
            "INSERT INTO spa.processed_event (dedup_key) VALUES ('x')",
            "DELETE FROM spa.outbox",
            "DELETE FROM spa.poison_obligation",
            "TRUNCATE spa.outbox",
        ):
            await expect_error(partial(rows, connection, statement), DENIED)


async def test_worker_has_no_cross_tenant_reach(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_worker") as connection:
        assert await rows(connection, "SELECT 1 FROM spa.outbox") == []
        assert await rows(connection, "SELECT 1 FROM spa.processed_event") == []


@pytest.mark.parametrize(
    "query",
    [
        "SELECT 1 FROM spa.outbox",
        "SELECT 1 FROM spa.tenant",
        "SELECT * FROM auth.my_memberships()",
    ],
)
async def test_scanner_has_no_access_yet(cluster: Cluster, query: str) -> None:
    # Its constrained functions arrive with SPA-28; until then it reaches nothing.
    async with transaction(cluster, "spa_scanner", A) as connection:
        await expect_error(lambda: rows(connection, query), DENIED)


@pytest.mark.parametrize("role", ["spa_app", "spa_worker", "spa_dispatcher", "spa_migrator"])
async def test_no_role_can_create_temporary_objects(cluster: Cluster, role: str) -> None:
    # Without TEMP, nothing can shadow a name through pg_temp.
    async with transaction(cluster, role) as connection:
        await expect_error(lambda: rows(connection, "CREATE TEMP TABLE shadow (x int)"), DENIED)


async def test_audit_rows_of_another_tenant_are_invisible(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_app", A) as connection:
        assert (
            await rows(connection, "SELECT 1 FROM spa.audit_event WHERE id = :b", b=AUDIT_B) == []
        )
