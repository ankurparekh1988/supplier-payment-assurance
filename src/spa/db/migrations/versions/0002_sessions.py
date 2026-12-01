"""Sessions, step-up challenges, the membership lock and the record-class vocabulary.

Revision ID: 0002
Revises: 0001

``user_session`` rows are never deleted: an expired row stays as the high-water mark
of the latest verified sign-in, so the same proof can't recreate it. The membership
lock is a narrow function rather than an UPDATE grant to ``spa_app``: ``FOR SHARE``
needs UPDATE on a column, and a direct grant would let the API revoke or un-revoke.
"""

from alembic import op

from spa.db.rls import CURRENT_TENANT, forced_rls, tenant_policy

revision = "0002"
down_revision = "0001"
branch_labels = None
depends_on = None

RECORD_CLASSES = ("payment", "supplier", "flag", "case", "invoice", "decision", "evidence")
_CLASS_LIST = ", ".join(f"'{name}'" for name in RECORD_CLASSES)
_AUTH_OID = "NULLIF(current_setting('app.auth_oid', true), '')::uuid"
_AUTH_TID = "NULLIF(current_setting('app.auth_tid', true), '')::uuid"
_SID = "CHECK (sid ~ '^[A-Za-z0-9._:-]{1,128}$')"
_KEY = "tenant_id, directory_tid, subject_oid, sid"

TABLES = [
    f"""CREATE TABLE spa.user_session (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        directory_tid uuid NOT NULL,
        subject_oid uuid NOT NULL,
        sid text NOT NULL {_SID},
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        last_seen_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        fresh_auth_at timestamptz NOT NULL,
        PRIMARY KEY ({_KEY})
    )""",
    # One challenge per session key; a new one replaces it. Only the nonce's hash.
    f"""CREATE TABLE spa.step_up_challenge (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        directory_tid uuid NOT NULL,
        subject_oid uuid NOT NULL,
        sid text NOT NULL {_SID},
        nonce_hash bytea NOT NULL CHECK (octet_length(nonce_hash) = 32),
        issued_at timestamptz NOT NULL,
        expires_at timestamptz NOT NULL,
        consumed_at timestamptz,
        PRIMARY KEY ({_KEY}),
        CHECK (expires_at > issued_at AND expires_at <= issued_at + interval '5 minutes'),
        CHECK (consumed_at IS NULL OR consumed_at >= issued_at)
    )""",
]

VOCABULARY = [
    # The format rule becomes the approved list; existing rows outside it make this fail.
    "ALTER TABLE spa.engagement DROP CONSTRAINT engagement_record_classes_check",
    "ALTER TABLE spa.engagement ADD CONSTRAINT engagement_record_classes CHECK ("
    "cardinality(record_classes) > 0 AND array_position(record_classes, NULL) IS NULL "
    f"AND record_classes <@ ARRAY[{_CLASS_LIST}]::text[])",
]

GRANTS = [
    "GRANT SELECT, INSERT (tenant_id, directory_tid, subject_oid, sid, fresh_auth_at), "
    "UPDATE (last_seen_at, fresh_auth_at) ON spa.user_session TO spa_app",
    "GRANT SELECT, INSERT (tenant_id, directory_tid, subject_oid, sid, nonce_hash, issued_at, "
    "expires_at), UPDATE (nonce_hash, issued_at, expires_at, consumed_at) "
    "ON spa.step_up_challenge TO spa_app",
    # The lock function's owner: FOR SHARE needs UPDATE on some column, and the
    # policy below refuses every actual update (WITH CHECK false).
    "GRANT UPDATE (revoked_at) ON spa.membership TO spa_auth_owner",
    "CREATE POLICY auth_lock ON spa.membership AS PERMISSIVE FOR UPDATE TO spa_auth_owner "
    f"USING (revoked_at IS NULL AND subject_oid = {_AUTH_OID} AND directory_tid = {_AUTH_TID} "
    f"AND tenant_id = {CURRENT_TENANT}) WITH CHECK (false)",
]

LOCK = [
    # Locks stay with the caller's transaction until it ends. Live roles are unique per
    # subject and tenant, so ordering by role is a stable lock order. (Constants only.)
    f"""CREATE FUNCTION auth.lock_my_membership()
        RETURNS TABLE (role text, engagement_id uuid)
        LANGUAGE sql VOLATILE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT m.role, m.engagement_id
              FROM spa.membership AS m
             WHERE m.revoked_at IS NULL
               AND m.subject_oid = {_AUTH_OID}
               AND m.directory_tid = {_AUTH_TID}
               AND m.tenant_id = {CURRENT_TENANT}
             ORDER BY m.role
               FOR SHARE
        $$""",  # noqa: S608
    "REVOKE ALL ON FUNCTION auth.lock_my_membership() FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION auth.lock_my_membership() TO spa_app",
    "GRANT CREATE ON SCHEMA auth TO spa_auth_owner",
    "ALTER FUNCTION auth.lock_my_membership() OWNER TO spa_auth_owner",
    "REVOKE CREATE ON SCHEMA auth FROM spa_auth_owner",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add sessions, challenges, the lock function and the vocabulary."""
    rls: list[str] = []
    for table in ("spa.user_session", "spa.step_up_challenge"):
        rls += [*forced_rls(table), tenant_policy(table)]
    _execute([*TABLES, *rls, *VOCABULARY, *GRANTS, *LOCK])


def downgrade() -> None:
    """Remove what ``upgrade`` added and restore the format-only class check."""
    _execute(
        [
            "GRANT USAGE ON SCHEMA auth TO spa_auth_owner",
            "SET ROLE spa_auth_owner",
            "DROP FUNCTION auth.lock_my_membership()",
            "RESET ROLE",
            "REVOKE USAGE ON SCHEMA auth FROM spa_auth_owner",
            "DROP POLICY auth_lock ON spa.membership",
            "REVOKE UPDATE (revoked_at) ON spa.membership FROM spa_auth_owner",
            "DROP TABLE spa.step_up_challenge, spa.user_session",
            "ALTER TABLE spa.engagement DROP CONSTRAINT engagement_record_classes",
            "ALTER TABLE spa.engagement ADD CONSTRAINT engagement_record_classes_check CHECK ("
            "cardinality(record_classes) > 0 "
            "AND array_position(record_classes, NULL) IS NULL "
            "AND array_to_string(record_classes, ',') ~ '^[a-z][a-z0-9_]*(,[a-z][a-z0-9_]*)*$' "
            "AND cardinality(string_to_array(array_to_string(record_classes, ','), ',')) "
            "= cardinality(record_classes))",
        ]
    )
