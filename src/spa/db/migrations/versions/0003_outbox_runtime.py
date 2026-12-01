"""Outbox runtime: terminal age, replay lineage, sweep index and runtime write grants.

Revision ID: 0003
Revises: 0002

Retention ages a row from when it became terminal (``terminal_at``), not from its
creation, so a long-running or newly replayed task is never pruned early. A replay
records the admin as oid **and** directory. Grants are the columns each identity
actually writes; the dispatcher still sees outbox metadata only, and now the tenant
of each ``processed_event`` so its dedup check never crosses tenants.
"""

from alembic import op

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None

_TERMINAL = "('DONE', 'DEAD', 'POISONED')"

SCHEMA = [
    "ALTER TABLE spa.outbox ADD COLUMN terminal_at timestamptz",
    "ALTER TABLE spa.outbox ADD COLUMN replayed_by_tid uuid",
    # Existing terminal rows (none in practice) take their creation time as a floor.
    f"UPDATE spa.outbox SET terminal_at = created_at WHERE status IN {_TERMINAL}",  # noqa: S608
    "ALTER TABLE spa.outbox ADD CONSTRAINT outbox_terminal_at CHECK "
    f"((status IN {_TERMINAL}) = (terminal_at IS NOT NULL))",
    "ALTER TABLE spa.outbox ADD CONSTRAINT outbox_terminal_unleased CHECK "
    f"(status NOT IN {_TERMINAL} OR lease_owner IS NULL)",
    "ALTER TABLE spa.outbox ADD CONSTRAINT outbox_replayed_by_directory CHECK "
    "((replayed_by IS NULL) = (replayed_by_tid IS NULL))",
    # The sweep's order and predicate, exactly as the dispatcher writes them.
    "CREATE INDEX outbox_due ON spa.outbox ((coalesce(last_published_at, created_at)), id) "
    "WHERE status IN ('PENDING', 'PUBLISHED')",
    "DROP INDEX spa.outbox_terminal",
    "CREATE INDEX outbox_terminal ON spa.outbox (tenant_id, terminal_at) "
    f"WHERE status IN {_TERMINAL}",
]

GRANTS = [
    # Worker: lease, outcome and failure columns; obligations; prune; the membership lock.
    "GRANT UPDATE (status, outcome, lease_owner, lease_gen, lease_until, failure_count, "
    "terminal_at) ON spa.outbox TO spa_worker",
    "GRANT SELECT, INSERT (outbox_id, replay_count, tenant_id) ON spa.poison_obligation "
    "TO spa_worker",
    "GRANT DELETE ON spa.outbox, spa.processed_event, spa.poison_obligation TO spa_worker",
    # Only the function's NOLOGIN owner may grant on it; the migrator enters it briefly.
    "GRANT USAGE ON SCHEMA auth TO spa_auth_owner",
    "SET ROLE spa_auth_owner",
    "GRANT EXECUTE ON FUNCTION auth.lock_my_membership() TO spa_worker",
    "RESET ROLE",
    "REVOKE USAGE ON SCHEMA auth FROM spa_auth_owner",
    # API: read back what replay and fail need, and change only those columns.
    "GRANT SELECT (id, tenant_id, event_type, dedup_key, status, lease_until, failure_count, "
    "replay_count, created_at) ON spa.outbox TO spa_app",
    "GRANT UPDATE (status, failure_count, replay_count, replayed_by, replayed_by_tid, "
    "lease_owner, lease_until, publish_count, last_published_at, terminal_at) "
    "ON spa.outbox TO spa_app",
    "GRANT SELECT (tenant_id, outbox_id) ON spa.processed_event TO spa_app",
    "GRANT INSERT (outbox_id, replay_count, tenant_id) ON spa.poison_obligation TO spa_app",
    # Dispatcher: the tenant beside the dedup key, nothing else new.
    "GRANT SELECT (tenant_id) ON spa.processed_event TO spa_dispatcher",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the columns, constraints, indexes and grants."""
    _execute([*SCHEMA, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added."""
    _execute(
        [
            "REVOKE SELECT (tenant_id) ON spa.processed_event FROM spa_dispatcher",
            "REVOKE INSERT (outbox_id, replay_count, tenant_id) ON spa.poison_obligation "
            "FROM spa_app",
            "REVOKE SELECT (tenant_id, outbox_id) ON spa.processed_event FROM spa_app",
            "REVOKE UPDATE (status, failure_count, replay_count, replayed_by, replayed_by_tid, "
            "lease_owner, lease_until, publish_count, last_published_at, terminal_at) "
            "ON spa.outbox FROM spa_app",
            "REVOKE SELECT (id, tenant_id, event_type, dedup_key, status, lease_until, "
            "failure_count, replay_count, created_at) ON spa.outbox FROM spa_app",
            "GRANT USAGE ON SCHEMA auth TO spa_auth_owner",
            "SET ROLE spa_auth_owner",
            "REVOKE EXECUTE ON FUNCTION auth.lock_my_membership() FROM spa_worker",
            "RESET ROLE",
            "REVOKE USAGE ON SCHEMA auth FROM spa_auth_owner",
            "REVOKE DELETE ON spa.outbox, spa.processed_event, spa.poison_obligation "
            "FROM spa_worker",
            "REVOKE SELECT, INSERT (outbox_id, replay_count, tenant_id) "
            "ON spa.poison_obligation FROM spa_worker",
            "REVOKE UPDATE (status, outcome, lease_owner, lease_gen, lease_until, failure_count, "
            "terminal_at) ON spa.outbox FROM spa_worker",
            "DROP INDEX spa.outbox_terminal",
            "CREATE INDEX outbox_terminal ON spa.outbox (created_at) "
            "WHERE status IN ('DONE', 'POISONED')",
            "DROP INDEX spa.outbox_due",
            "ALTER TABLE spa.outbox DROP CONSTRAINT outbox_replayed_by_directory",
            "ALTER TABLE spa.outbox DROP CONSTRAINT outbox_terminal_unleased",
            "ALTER TABLE spa.outbox DROP CONSTRAINT outbox_terminal_at",
            "ALTER TABLE spa.outbox DROP COLUMN replayed_by_tid",
            "ALTER TABLE spa.outbox DROP COLUMN terminal_at",
        ]
    )
