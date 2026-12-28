"""Share a published draft within its tenant: no longer only with its requester.

Revision ID: 0016
Revises: 0015

Analysts cover for each other, so the app reads any published draft of a case its
caller can see. The tenant, classification and member-only policies still decide which
rows those are; the service decides who in the tenant may read the content. No row
changes.
"""

from alembic import op

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None

SHARED = (
    "CREATE POLICY draft_published_only ON spa.case_file_draft AS RESTRICTIVE FOR SELECT "
    "TO spa_app USING (status = 'PUBLISHED')"
)
REQUESTER_ONLY = (
    "CREATE POLICY draft_requester_only ON spa.case_file_draft AS RESTRICTIVE FOR SELECT "
    "TO spa_app USING (status = 'PUBLISHED' "
    "AND requester_directory = NULLIF(current_setting('app.auth_tid', true), '')::uuid "
    "AND requester_oid = NULLIF(current_setting('app.auth_oid', true), '')::uuid)"
)


def upgrade() -> None:
    """Replace the requester-only read with a published-only one."""
    op.execute("DROP POLICY draft_requester_only ON spa.case_file_draft")
    op.execute(SHARED)


def downgrade() -> None:
    """Restore the requester-only read."""
    op.execute("DROP POLICY draft_published_only ON spa.case_file_draft")
    op.execute(REQUESTER_ONLY)
