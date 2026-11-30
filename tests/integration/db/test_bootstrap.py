"""``auth.my_memberships()``: the subject comes only from the verified-token settings."""

from collections.abc import AsyncIterator
from uuid import uuid4

import pytest

from spa.db.context import AuthMode, IdentityContext, TenantContext
from tests.integration.db.seed import (
    AUDITOR,
    DIRECTORY_1,
    DIRECTORY_2,
    ENGAGEMENT_A,
    SUBJECT,
    TENANT_A,
    TENANT_B,
    TENANT_C,
)
from tests.integration.db.support import (
    Cluster,
    connect,
    expect_error,
    require_database,
    rows,
    transaction,
)

require_database()
pytestmark = pytest.mark.integration

CALL = "SELECT * FROM auth.my_memberships()"


@pytest.mark.parametrize("role", ["spa_app", "spa_worker"])
async def test_returns_only_the_subjects_active_memberships(cluster: Cluster, role: str) -> None:
    async with transaction(cluster, role, IdentityContext(SUBJECT, DIRECTORY_1)) as connection:
        found = await rows(connection, CALL)
    # The revoked ap_approver row in A is never returned; C belongs to directory 2.
    assert found == sorted([(TENANT_A, "assurance_analyst", None), (TENANT_B, "ap_clerk", None)])


async def test_the_directory_is_part_of_the_match(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_app", IdentityContext(SUBJECT, DIRECTORY_2)) as connection:
        assert await rows(connection, CALL) == [(TENANT_C, "admin", None)]
    async with transaction(cluster, "spa_app", IdentityContext(AUDITOR, DIRECTORY_2)) as connection:
        assert await rows(connection, CALL) == []


async def test_returns_only_the_three_specified_columns(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_app", IdentityContext(AUDITOR, DIRECTORY_1)) as connection:
        result = await connection.exec_driver_sql(CALL)
        assert list(result.keys()) == ["tenant_id", "role", "engagement_id"]
        assert [tuple(r) for r in result.all()] == [(TENANT_A, "auditor", ENGAGEMENT_A)]


@pytest.mark.parametrize(
    "settings",
    [
        {},
        {"app.auth_oid": str(SUBJECT)},
        {"app.auth_tid": str(DIRECTORY_1)},
        {"app.auth_oid": "", "app.auth_tid": ""},
        {"app.auth_oid": str(uuid4()), "app.auth_tid": str(DIRECTORY_1)},
    ],
)
async def test_missing_empty_or_foreign_settings_return_nothing(
    cluster: Cluster, settings: dict[str, str]
) -> None:
    async with transaction(cluster, "spa_app") as connection:
        for key, value in settings.items():
            await rows(connection, "SELECT set_config(:k, :v, true)", k=key, v=value)
        assert await rows(connection, CALL) == []


async def test_a_malformed_setting_fails_closed(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_app") as connection:
        await rows(connection, "SELECT set_config('app.auth_oid', 'not-a-uuid', true)")
        await rows(connection, "SELECT set_config('app.auth_tid', :t, true)", t=str(DIRECTORY_1))
        await expect_error(lambda: rows(connection, CALL), "22P02")


async def test_a_tenant_context_carries_no_subject(cluster: Cluster) -> None:
    context = TenantContext(TENANT_A, AuthMode.MEMBER)
    async with transaction(cluster, "spa_app", context) as connection:
        assert await rows(connection, CALL) == []


async def test_a_selected_tenant_does_not_widen_the_result(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_app", IdentityContext(AUDITOR, DIRECTORY_1)) as connection:
        await rows(connection, "SELECT set_config('app.tenant_id', :b, true)", b=str(TENANT_B))
        assert await rows(connection, CALL) == [(TENANT_A, "auditor", ENGAGEMENT_A)]


@pytest.mark.parametrize("role", ["spa_dispatcher", "spa_scanner"])
async def test_other_roles_cannot_call_it(cluster: Cluster, role: str) -> None:
    async with transaction(cluster, role, IdentityContext(SUBJECT, DIRECTORY_1)) as connection:
        await expect_error(lambda: rows(connection, CALL), "42501")


async def test_the_agent_role_cannot_call_it(cluster: Cluster) -> None:
    async with transaction(cluster, "spa_worker", IdentityContext(SUBJECT, DIRECTORY_1)) as conn:
        await rows(conn, "SET LOCAL ROLE spa_agent_ro")
        await expect_error(lambda: rows(conn, CALL), "42501")


@pytest.fixture
async def outsider(cluster: Cluster) -> AsyncIterator[str]:
    """A login with only PUBLIC's privileges, plus CONNECT so it can try."""
    password = uuid4().hex
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql("DROP ROLE IF EXISTS spa_it_outsider")
        await admin.exec_driver_sql(f"CREATE ROLE spa_it_outsider LOGIN PASSWORD '{password}'")
        await admin.exec_driver_sql(
            f"GRANT CONNECT ON DATABASE {cluster.database} TO spa_it_outsider"
        )
        await admin.commit()
    cluster.passwords["spa_it_outsider"] = password
    try:
        yield "spa_it_outsider"
    finally:
        del cluster.passwords["spa_it_outsider"]
        async with connect(cluster, "admin") as admin:
            await admin.exec_driver_sql(
                f"REVOKE CONNECT ON DATABASE {cluster.database} FROM spa_it_outsider"
            )
            await admin.exec_driver_sql("DROP ROLE spa_it_outsider")
            await admin.commit()


async def test_public_cannot_call_it(cluster: Cluster, outsider: str) -> None:
    async with transaction(cluster, outsider, IdentityContext(SUBJECT, DIRECTORY_1)) as connection:
        await expect_error(lambda: rows(connection, CALL), "42501")


async def test_the_owner_policy_is_scoped_to_the_subject(cluster: Cluster) -> None:
    # Direct reads as the owner: nothing without a subject, even with a tenant selected,
    # and never a revoked row or another subject's.
    async with transaction(cluster, "spa_migrator") as connection:
        await rows(connection, "SET LOCAL ROLE spa_auth_owner")
        await rows(connection, "SELECT set_config('app.tenant_id', :a, true)", a=str(TENANT_A))
        assert await rows(connection, "SELECT tenant_id FROM spa.membership") == []
        await rows(connection, "SELECT set_config('app.auth_oid', :o, true)", o=str(SUBJECT))
        await rows(connection, "SELECT set_config('app.auth_tid', :t, true)", t=str(DIRECTORY_1))
        found = await rows(connection, "SELECT tenant_id, role, revoked_at FROM spa.membership")
        assert sorted(found) == [
            (TENANT_A, "assurance_analyst", None),
            (TENANT_B, "ap_clerk", None),
        ]
        await expect_error(lambda: rows(connection, "SELECT id FROM spa.membership"), "42501")
