"""The agent's reads: three security-barrier views over the pinned case revision.

Revision ID: 0014
Revises: 0013

The agent role (entered by the worker with ``SET ROLE``) gets SELECT on these views and
nothing else. They belong to the NOLOGIN view owner, which reads only the listed source
columns through SELECT-only tenant policies; the sources' existing member-or-service,
classification and engagement restrictions apply to it too. The views hold no data, so a
populated database upgrades and downgrades without touching any row.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

from alembic import op

from spa.db.agent_sql import OWNER_READS, VIEWS, owner_policies, views

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Grant the owner its columns and policies, create the views, hand them over."""
    statements = [
        "GRANT USAGE ON SCHEMA spa TO spa_view_owner",
        *(f"GRANT SELECT ({cols}) ON spa.{t} TO spa_view_owner" for t, cols in OWNER_READS.items()),
        *owner_policies(),
        *views(),
        "GRANT USAGE ON SCHEMA spa TO spa_agent_ro",
        *(f"GRANT SELECT ON spa.{v} TO spa_agent_ro" for v in VIEWS),
        # Hand the views to their NOLOGIN owner (the 0008 pattern).
        "GRANT CREATE ON SCHEMA spa TO spa_view_owner",
        *(f"ALTER VIEW spa.{v} OWNER TO spa_view_owner" for v in VIEWS),
        "REVOKE CREATE ON SCHEMA spa FROM spa_view_owner",
    ]
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def downgrade() -> None:
    """Drop the views, policies and grants ``upgrade`` added."""
    statements = [
        # Only the owner can drop its views; the migrator enters it briefly.
        "SET ROLE spa_view_owner",
        *(f"DROP VIEW spa.{v}" for v in VIEWS),
        "RESET ROLE",
        "REVOKE USAGE ON SCHEMA spa FROM spa_agent_ro",
        *(f"DROP POLICY agent_view_read ON spa.{t}" for t in OWNER_READS),
        *(
            f"REVOKE SELECT ({cols}) ON spa.{t} FROM spa_view_owner"
            for t, cols in OWNER_READS.items()
        ),
        "REVOKE USAGE ON SCHEMA spa FROM spa_view_owner",
    ]
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)
