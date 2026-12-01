"""``audit_event`` is logically append-only, with database-set id and time.

The owner's refusals are proven on a row it can see under its tenant context, so a
trigger actually fired: an UPDATE that matched no rows would prove nothing.
"""

from functools import partial
from uuid import UUID

import pytest

from spa.db.context import AuthMode, TenantContext
from tests.integration.db.seed import AUDIT_A, TENANT_A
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

A = TenantContext(TENANT_A, AuthMode.MEMBER)
LONE = UUID("00000000-0000-4000-8000-0000000000ff")
APPEND_ONLY = "audit_event is append-only"
_INSERT = (
    "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "outcome, reason) VALUES (:t, 'HUMAN', 'p:1', 'case.decide', 'case', 'REFUSED', "
    "'stale_evidence') RETURNING id, occurred_at"
)


@pytest.mark.parametrize("role", ["spa_app", "spa_worker"])
async def test_runtime_roles_append_and_the_database_sets_id_and_time(
    cluster: Cluster, role: str
) -> None:
    async with transaction(cluster, role, A) as connection:
        ((new_id, occurred_at),) = await rows(connection, _INSERT, t=TENANT_A)
        assert new_id is not None and occurred_at.tzinfo is not None
        for column, value in (("occurred_at", "'2000-01-01'"), ("id", "gen_random_uuid()")):
            statement = (
                f"INSERT INTO spa.audit_event (tenant_id, {column}, actor_kind, actor_pseudonym, "
                f"action, object_type, outcome) VALUES (:t, {value}, 'HUMAN', 'p:1', 'a', 'b', "
                "'FAILED')"
            )
            await expect_error(partial(rows, connection, statement, t=TENANT_A), "42501")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE spa.audit_event SET reason = 'edited'",
        "DELETE FROM spa.audit_event",
        "TRUNCATE spa.audit_event",
    ],
)
@pytest.mark.parametrize("role", ["spa_app", "spa_worker"])
async def test_runtime_roles_hold_no_change_privilege(
    cluster: Cluster, role: str, statement: str
) -> None:
    async with transaction(cluster, role, A) as connection:
        await expect_error(lambda: rows(connection, statement), "42501")


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE spa.audit_event SET reason = 'edited' WHERE id = :id",
        "DELETE FROM spa.audit_event WHERE id = :id",
        "TRUNCATE spa.audit_event",
    ],
)
async def test_even_the_owner_is_refused_by_the_triggers(cluster: Cluster, statement: str) -> None:
    async with transaction(cluster, "spa_migrator", A) as connection:
        assert await rows(connection, "SELECT 1 FROM spa.audit_event WHERE id = :id", id=AUDIT_A)
        await expect_error(lambda: rows(connection, statement, id=AUDIT_A), "P0001", APPEND_ONLY)
    async with connect(cluster, "admin") as admin:
        assert await rows(
            admin, "SELECT reason FROM spa.audit_event WHERE id = :id", id=AUDIT_A
        ) == [(None,)]


@pytest.mark.parametrize(
    ("column", "value"),
    [
        ("reason", "'free text with spaces'"),
        ("action", "'Case Decide'"),
        ("actor_pseudonym", "'Jane Smith'"),
        ("after_state", "'released by jane'"),
        ("outcome", "'MAYBE'"),
    ],
)
async def test_fields_are_bounded_identifiers(cluster: Cluster, column: str, value: str) -> None:
    base = {
        "actor_kind": "'HUMAN'",
        "actor_pseudonym": "'p:1'",
        "action": "'case.decide'",
        "object_type": "'case'",
        "outcome": "'FAILED'",
    } | {column: value}
    statement = (
        f"INSERT INTO spa.audit_event (tenant_id, {', '.join(base)}) "
        f"VALUES (:t, {', '.join(base.values())})"
    )
    async with transaction(cluster, "spa_app", A) as connection:
        await expect_error(lambda: rows(connection, statement, t=TENANT_A), "23514")


async def test_deleting_a_tenant_never_cascades_into_audit(cluster: Cluster) -> None:
    # A tenant whose only dependent row is an audit event: the delete is refused.
    async with connect(cluster, "admin") as admin:
        await admin.begin()
        await rows(admin, "INSERT INTO spa.tenant (id, status) VALUES (:x, 'ACTIVE')", x=LONE)
        await rows(
            admin,
            "INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action, "
            "object_type, outcome) VALUES (:x, 'SYSTEM', 'sys', 'tenant.create', 'tenant', "
            "'SUCCEEDED')",
            x=LONE,
        )
        await expect_error(
            lambda: rows(admin, "DELETE FROM spa.tenant WHERE id = :x", x=LONE), "23503", "audit"
        )
        await admin.rollback()
