"""Declarative rules: membership exclusivity, auditor shape, outbox and engagement checks."""

import asyncio
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from spa.db import context
from spa.db.context import AuthMode, TenantContext
from tests.integration.db.seed import (
    DIRECTORY_1,
    ENGAGEMENT_A,
    OUTBOX_A,
    SUBJECT,
    TENANT_A,
    TENANT_B,
)
from tests.integration.db.support import (
    Cluster,
    connect,
    expect_error,
    require_database,
    rows,
    sqlstate,
    transaction,
)

require_database()
pytestmark = pytest.mark.integration

A = TenantContext(TENANT_A, AuthMode.MEMBER)
CHECK, UNIQUE, FOREIGN = "23514", "23505", "23503"
_SUBJECT_SQL = (
    "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) VALUES (:t, :s, :k)"
)


async def test_concurrent_member_and_auditor_grants_let_exactly_one_commit(
    cluster: Cluster,
) -> None:
    subject = uuid4()
    async with (
        connect(cluster, "spa_migrator") as first,
        connect(cluster, "spa_migrator") as second,
    ):
        for connection in (first, second):
            await connection.begin()
            await context.apply(connection, A)
        await first.execute(text(_SUBJECT_SQL), {"t": TENANT_A, "s": subject, "k": "MEMBER"})
        # The second grant blocks on the first's uncommitted key, then fails.
        racing = asyncio.create_task(
            second.execute(text(_SUBJECT_SQL), {"t": TENANT_A, "s": subject, "k": "AUDITOR"})
        )
        await asyncio.sleep(0.3)
        assert not racing.done(), "the second grant should wait for the first"
        await first.commit()
        with pytest.raises(DBAPIError) as caught:
            await asyncio.wait_for(racing, timeout=10)
        assert sqlstate(caught.value) == UNIQUE
        await second.rollback()
    async with connect(cluster, "admin") as admin:
        kinds = (
            await admin.execute(
                text("SELECT kind FROM spa.membership_subject WHERE subject_oid = :s"),
                {"s": subject},
            )
        ).all()
        assert kinds == [("MEMBER",)]
        await admin.execute(
            text("DELETE FROM spa.membership_subject WHERE subject_oid = :s"), {"s": subject}
        )
        await admin.commit()


def _membership(
    role: str,
    kind: str,
    engagement: UUID | None,
    tenant: UUID = TENANT_A,
    subject: UUID = SUBJECT,
) -> str:
    return (
        "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, role, "
        f"engagement_id) VALUES (gen_random_uuid(), '{tenant}', '{subject}', '{DIRECTORY_1}', "
        f"'{kind}', '{role}', {f"'{engagement}'" if engagement else 'NULL'})"
    )


@pytest.mark.parametrize(
    ("statement", "state"),
    [
        (_membership("auditor", "AUDITOR", None), CHECK),  # auditor without engagement
        (_membership("auditor", "MEMBER", ENGAGEMENT_A), CHECK),  # auditor role, member kind
        (_membership("ap_clerk", "MEMBER", ENGAGEMENT_A), CHECK),  # member with engagement
        (_membership("ap_clerk", "AUDITOR", None), CHECK),  # wrong kind for the subject
        (_membership("superuser", "MEMBER", None), CHECK),  # not an FR-24 role
        (_membership("assurance_analyst", "MEMBER", None), UNIQUE),  # second active copy
    ],
)
async def test_membership_rules(cluster: Cluster, statement: str, state: str) -> None:
    async with transaction(cluster, "spa_migrator", A) as connection:
        await expect_error(lambda: rows(connection, statement), state)


async def test_membership_references_stay_in_tenant(cluster: Cluster) -> None:
    # A valid auditor subject in B can't use A's engagement: the composite key
    # (tenant_id, engagement_id) has no match in B.
    subject = uuid4()
    async with transaction(cluster, "spa_migrator", TenantContext(TENANT_B, AuthMode.MEMBER)) as c:
        await rows(c, _SUBJECT_SQL, t=TENANT_B, s=subject, k="AUDITOR")
        statement = _membership("auditor", "AUDITOR", ENGAGEMENT_A, TENANT_B, subject)
        await expect_error(lambda: rows(c, statement), FOREIGN, "engagement")


@pytest.mark.parametrize(
    "assignment",
    [
        "lease_owner = 'w1'",  # owner without expiry
        "lease_until = now()",  # expiry without owner
        "outcome = 'actor_revoked'",  # outcome on a non-terminal row
        "failure_count = -1",
        "replay_count = 1",  # replay without replayed_by
        "status = 'REJECTED'",  # removed state (architecture 8.1)
        "actor_directory_tid = NULL",  # a human actor without its directory
        "actor_kind = 'SERVICE', actor_service = 'svc', actor_oid = NULL",  # orphaned tid
    ],
)
async def test_outbox_row_invariants(cluster: Cluster, assignment: str) -> None:
    async with transaction(cluster, "spa_migrator", A) as connection:
        await expect_error(
            lambda: rows(
                connection, f"UPDATE spa.outbox SET {assignment} WHERE id = :a", a=OUTBOX_A
            ),
            CHECK,
        )


async def test_processed_event_must_match_its_outbox_row(cluster: Cluster) -> None:
    outbox = uuid4()
    async with transaction(cluster, "spa_migrator", A) as connection:
        await rows(
            connection,
            "INSERT INTO spa.outbox (id, tenant_id, event_type, dedup_key, actor_kind, "
            "actor_service) VALUES (:o, :a, 'x', 'own-key', 'SERVICE', 'svc')",
            o=outbox,
            a=TENANT_A,
        )
        await expect_error(
            lambda: rows(
                connection,
                "INSERT INTO spa.processed_event (tenant_id, dedup_key, outbox_id) "
                "VALUES (:a, 'not-its-key', :o)",
                a=TENANT_A,
                o=outbox,
            ),
            FOREIGN,
        )


@pytest.mark.parametrize(
    "classes", ["ARRAY[]::text[]", "ARRAY['pay,ment']", "ARRAY['Payment']", "ARRAY[NULL]::text[]"]
)
async def test_engagement_classes_are_plain_identifiers(cluster: Cluster, classes: str) -> None:
    async with transaction(cluster, "spa_migrator", A) as connection:
        await expect_error(
            lambda: rows(
                connection,
                "INSERT INTO spa.engagement (id, tenant_id, period_start, period_end, "
                f"record_classes) VALUES (gen_random_uuid(), :a, '2026-01-01', '2026-02-01', "
                f"{classes})",
                a=TENANT_A,
            ),
            CHECK,
        )
