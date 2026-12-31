"""The people the case API and e2e tests sign in as, and their memberships."""

from uuid import UUID

from sqlalchemy import text

from tests.integration.db.ingest_env import DATABASE, TENANT_A, TENANT_B
from tests.integration.db.support import Cluster, connect
from tests.tokens import DIRECTORY

ANALYST = UUID("22000000-0000-4000-8000-000000000001")
APPROVER = UUID("22000000-0000-4000-8000-000000000002")
REVIEWER = UUID("22000000-0000-4000-8000-000000000003")
CLERK = UUID("22000000-0000-4000-8000-000000000004")
AUDITOR = UUID("22000000-0000-4000-8000-000000000005")
ANALYST_B = UUID("22000000-0000-4000-8000-000000000006")
ANALYST_2 = UUID("22000000-0000-4000-8000-000000000007")
ADMIN = UUID("22000000-0000-4000-8000-000000000008")
REVIEWER_B = UUID("22000000-0000-4000-8000-000000000009")
ENGAGEMENT = UUID("32000000-0000-4000-8000-000000000001")
PEOPLE = [
    (TENANT_A, ANALYST, "MEMBER", "assurance_analyst", None),
    (TENANT_A, APPROVER, "MEMBER", "ap_approver", None),
    (TENANT_A, REVIEWER, "MEMBER", "compliance_reviewer", None),
    (TENANT_A, CLERK, "MEMBER", "ap_clerk", None),
    (TENANT_A, AUDITOR, "AUDITOR", "auditor", ENGAGEMENT),
    (TENANT_B, ANALYST_B, "MEMBER", "assurance_analyst", None),
    (TENANT_A, ANALYST_2, "MEMBER", "assurance_analyst", None),
    (TENANT_A, ADMIN, "MEMBER", "admin", None),
    (TENANT_B, REVIEWER_B, "MEMBER", "compliance_reviewer", None),
]


async def seed_people(cluster: Cluster) -> None:
    """Insert the engagement and every membership once per database."""
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        found = (
            await admin.execute(
                text("SELECT 1 FROM spa.membership_subject WHERE subject_oid = :s"), {"s": ANALYST}
            )
        ).first()
        if found:
            return
        await admin.execute(
            text(
                "INSERT INTO spa.engagement (id, tenant_id, period_start, period_end, "
                "record_classes) VALUES (:e, :t, '2026-01-01', '2026-12-31', "
                "ARRAY['payment', 'case'])"
            ),
            {"e": ENGAGEMENT, "t": TENANT_A},
        )
        for tenant, subject, kind, role, engagement in PEOPLE:
            await admin.execute(
                text(
                    "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
                    "VALUES (:t, :s, :k) ON CONFLICT DO NOTHING"
                ),
                {"t": tenant, "s": subject, "k": kind},
            )
            await admin.execute(
                text(
                    "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, "
                    "kind, role, engagement_id) VALUES (gen_random_uuid(), :t, :s, :d, :k, :r, :e)"
                ),
                {"t": tenant, "s": subject, "d": DIRECTORY, "k": kind, "r": role, "e": engagement},
            )


async def seed_member(cluster: Cluster, oid: UUID, tid: UUID, role: str) -> None:
    """Add one real person's membership in tenant A (the owner's local sign-in check)."""
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(
            text(
                "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
                "VALUES (:t, :s, 'MEMBER') ON CONFLICT DO NOTHING"
            ),
            {"t": TENANT_A, "s": oid},
        )
        await admin.execute(
            text(
                "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, "
                "role) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', :r)"
            ),
            {"t": TENANT_A, "s": oid, "d": tid, "r": role},
        )
