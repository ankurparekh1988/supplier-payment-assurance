"""The sign-in check's test member is seeded as the migrator, under forced row-level security."""

from collections.abc import Iterator
from typing import Any
from uuid import UUID

import pytest
from scripts.hosted.seed_member import ISOLATION_TENANT, TEST_TENANT, seed_member

from tests.integration.db.support import Cluster, connect, rows, run

OID = UUID("11111111-1111-4111-8111-111111111111")
TID = UUID("22222222-2222-4222-8222-222222222222")
OTHER = UUID("33333333-3333-4333-8333-333333333333")


async def _seed(cluster: Cluster, oid: UUID, tid: UUID) -> None:
    async with connect(cluster, "spa_migrator") as connection, connection.begin():
        await seed_member(connection, oid, tid)


async def _read(cluster: Cluster, sql: str, **params: Any) -> list[Any]:
    async with connect(cluster, "admin") as connection, connection.begin():
        return await rows(connection, sql, **params)


def _members(cluster: Cluster) -> list[Any]:
    sql = (
        "SELECT subject_oid, directory_tid, role FROM spa.membership "
        "WHERE tenant_id = :tenant AND revoked_at IS NULL"
    )
    return list(run(_read(cluster, sql, tenant=TEST_TENANT)))


def _elsewhere(cluster: Cluster) -> int:
    sql = "SELECT count(*) FROM spa.membership WHERE tenant_id <> :tenant"
    return int(run(_read(cluster, sql, tenant=TEST_TENANT))[0][0])


async def _remove(cluster: Cluster) -> None:
    async with connect(cluster, "admin") as connection, connection.begin():
        for table in ("spa.membership", "spa.membership_subject"):
            await rows(
                connection, f"DELETE FROM {table} WHERE tenant_id = :tenant", tenant=TEST_TENANT
            )
        for tenant in (TEST_TENANT, ISOLATION_TENANT):
            await rows(connection, "DELETE FROM spa.tenant WHERE id = :tenant", tenant=tenant)


@pytest.fixture
def seeded(cluster: Cluster) -> Iterator[Cluster]:
    """The shared database, with the test tenant removed again afterwards."""
    yield cluster
    run(_remove(cluster))


def test_the_migrator_seeds_one_admin_member_and_a_rerun_changes_nothing(
    seeded: Cluster,
) -> None:
    cluster = seeded
    others = _elsewhere(cluster)
    run(_seed(cluster, OID, TID))
    run(_seed(cluster, OID, TID))
    assert _members(cluster) == [(OID, TID, "admin")]
    assert _elsewhere(cluster) == others  # only the test tenant is touched
    found = run(_read(cluster, "SELECT status FROM spa.tenant WHERE id = :t", t=ISOLATION_TENANT))
    assert [row[0] for row in found] == ["ACTIVE"]  # the campaign's second tenant, no members


def test_another_person_replaces_the_earlier_member(seeded: Cluster) -> None:
    cluster = seeded
    run(_seed(cluster, OID, TID))
    run(_seed(cluster, OTHER, TID))
    assert _members(cluster) == [(OTHER, TID, "admin")]
