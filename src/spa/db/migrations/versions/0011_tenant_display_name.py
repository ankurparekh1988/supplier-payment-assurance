"""A tenant's display name, for the review UI's header.

Revision ID: 0011
Revises: 0010

The UI named nobody: ``/me`` returned the tenant's ID only. The name is optional (a
tenant without one shows no organisation), trimmed and bounded, and the app role reads
it beside the ID and status it already reads.
"""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    """Add the optional, bounded display name and let the app role read it."""
    bind = op.get_bind()
    # Flat ANDs, not BETWEEN: BETWEEN is stored nested, which a dump and restore flattens,
    # and the checkpoint's catalog fingerprint must survive a restore unchanged.
    bind.exec_driver_sql(
        "ALTER TABLE spa.tenant ADD COLUMN display_name text "
        "CHECK (display_name IS NULL OR (char_length(display_name) >= 1 "
        "AND char_length(display_name) <= 120 AND display_name = btrim(display_name)))"
    )
    bind.exec_driver_sql("GRANT SELECT (display_name) ON spa.tenant TO spa_app")


def downgrade() -> None:
    """Drop the display name (and with it the column grant)."""
    op.get_bind().exec_driver_sql("ALTER TABLE spa.tenant DROP COLUMN display_name")
