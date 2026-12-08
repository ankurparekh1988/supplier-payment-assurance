"""Qualification before any runtime login: the catalog against the registry, as it is now."""

from collections.abc import AsyncIterator

import pytest

from spa.db.qualify import qualify
from tests.integration.db.support import Cluster, connect, require_database

require_database()
pytestmark = pytest.mark.integration

# Locally every runtime role keeps LOGIN (password mode); the checkpoint role is fenced.
LOCAL_LOGINS = frozenset({"spa_app", "spa_worker", "spa_dispatcher", "spa_scanner"})


async def _qualify(cluster: Cluster, logins: frozenset[str] = LOCAL_LOGINS) -> list[str]:
    async with connect(cluster, "admin") as admin:
        return await qualify(admin, logins)


@pytest.fixture
async def undo(cluster: Cluster) -> AsyncIterator[list[str]]:
    statements: list[str] = []
    yield statements
    async with connect(cluster, "admin") as admin:
        for statement in statements:
            await admin.exec_driver_sql(statement)
        await admin.commit()


async def test_a_provisioned_and_migrated_database_qualifies(cluster: Cluster) -> None:
    assert await _qualify(cluster) == []


async def test_an_unexpected_login_set_is_reported(cluster: Cluster) -> None:
    problems = await _qualify(cluster, frozenset({"spa_worker", "spa_dispatcher"}))
    assert "logins: spa_app can log in but shouldn't now" in problems
    assert "logins: spa_scanner can log in but shouldn't now" in problems


@pytest.mark.parametrize(
    ("change", "revert", "expected"),
    [
        (
            "GRANT INSERT ON spa.outbox TO spa_checkpoint",
            "REVOKE INSERT ON spa.outbox FROM spa_checkpoint",
            "spa_checkpoint: INSERT on spa.outbox",
        ),
        (
            "GRANT EXECUTE ON FUNCTION spa.window_admit(boolean) TO spa_checkpoint",
            "REVOKE EXECUTE ON FUNCTION spa.window_admit(boolean) FROM spa_checkpoint",
            "spa_checkpoint: EXECUTE on spa.window_admit(boolean)",
        ),
        (
            "REVOKE SELECT ON spa.payment FROM spa_checkpoint",
            "GRANT SELECT ON spa.payment TO spa_checkpoint",
            "spa_checkpoint: no SELECT on spa.payment",
        ),
        (
            "ALTER TABLE spa.outbox NO FORCE ROW LEVEL SECURITY",
            "ALTER TABLE spa.outbox FORCE ROW LEVEL SECURITY",
            "spa.outbox: row-level security not forced",
        ),
        (
            "ALTER ROLE spa_app BYPASSRLS",
            "ALTER ROLE spa_app NOBYPASSRLS",
            "role spa_app has unsafe attributes",
        ),
        (
            "GRANT spa_migrator TO spa_dispatcher",
            "REVOKE spa_migrator FROM spa_dispatcher",
            "spa_dispatcher in spa_migrator",
        ),
    ],
)
async def test_each_drift_is_reported(
    cluster: Cluster, undo: list[str], change: str, revert: str, expected: str
) -> None:
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql(change)
        await admin.commit()
    undo.append(revert)
    problems = await _qualify(cluster)
    assert any(expected in p for p in problems), problems


async def test_the_administrator_still_holding_an_owner_is_reported(
    cluster: Cluster, undo: list[str]
) -> None:
    # A restore that didn't give its temporary membership back.
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql("CREATE ROLE spa_qualify_admin NOLOGIN CREATEROLE")
        await admin.exec_driver_sql("GRANT spa_migrator TO spa_qualify_admin WITH SET TRUE")
        await admin.commit()
    undo.extend(["DROP OWNED BY spa_qualify_admin", "DROP ROLE spa_qualify_admin"])
    problems = await _qualify(cluster)
    assert any("spa_qualify_admin" in p and "spa_migrator" in p for p in problems), problems
