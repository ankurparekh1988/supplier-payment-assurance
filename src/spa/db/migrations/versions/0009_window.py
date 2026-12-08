"""The hosted window's state, its admission check, and the checkpoint role's reads.

Revision ID: 0009
Revises: 0008

``spa.window_state`` is one row: ``RESTORING``, ``OPEN``, ``CLOSING`` or ``CLOSED``, the
window's epoch (a UUID version 7, new for every window) and a sequence number. It starts
``CLOSED`` with no epoch. It changes only through ``spa.window_transition``, which only
``spa_migrator`` may run: a compare-and-set on the sequence number, along the four
forward edges, under an exclusive transaction-scoped advisory lock.

``spa.window_admit`` is what a write transaction calls first when the process reads its
window state from the database. It takes the same advisory lock shared, then requires
``OPEN``; a startup job (worker or dispatcher only) is also admitted while
``RESTORING``. So a transition to ``CLOSING`` waits for every writer already admitted,
and admits nobody after it commits.

``spa_checkpoint`` gets read access to both application schemas, for the full logical
backup at window close: usage, and SELECT on every table, view and sequence, now and
for whatever later migrations create. It gets nothing else.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

from alembic import op

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

WINDOW_LOCK_KEY = -7867086967871664290
"""``spa.window``'s advisory key: the first 8 bytes of SHA-256 over the length-prefixed
name, as the other lock keys (``spa.db.cases.case_lock_key``) are derived."""

RUNTIME = "spa_app, spa_worker, spa_dispatcher"
SCHEMAS = ("spa", "auth")

TABLE = [
    """
    CREATE TABLE spa.window_state (
        singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
        state text NOT NULL CHECK (state IN ('RESTORING', 'OPEN', 'CLOSING', 'CLOSED')),
        epoch uuid,
        seq bigint NOT NULL CHECK (seq >= 0),
        changed_at timestamptz NOT NULL,
        changed_by text NOT NULL,
        CONSTRAINT window_state_epoch CHECK (epoch IS NOT NULL OR (state = 'CLOSED' AND seq = 0))
    )
    """,
    "INSERT INTO spa.window_state (state, epoch, seq, changed_at, changed_by) "
    "VALUES ('CLOSED', NULL, 0, clock_timestamp(), current_user)",
    f"GRANT SELECT (state, epoch, seq) ON spa.window_state TO {RUNTIME}",
    "GRANT USAGE ON SCHEMA spa TO spa_window_owner",
    "GRANT SELECT (state, epoch, seq), UPDATE (state, epoch, seq, changed_at, changed_by) "
    "ON spa.window_state TO spa_window_owner",
]

TRANSITION = f"""
CREATE FUNCTION spa.window_transition(expected_seq bigint, target text, new_epoch uuid)
RETURNS bigint LANGUAGE plpgsql SECURITY DEFINER SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    current_state text;
    current_epoch uuid;
    current_seq bigint;
BEGIN
    PERFORM pg_advisory_xact_lock({WINDOW_LOCK_KEY});
    SELECT w.state, w.epoch, w.seq INTO current_state, current_epoch, current_seq
        FROM spa.window_state AS w FOR UPDATE;
    IF current_seq IS DISTINCT FROM expected_seq THEN
        RAISE EXCEPTION 'window state changed: seq % is now %', expected_seq, current_seq
            USING ERRCODE = 'SPA02';
    END IF;
    IF current_state = 'RESTORING' AND target = 'RESTORING' THEN
        -- A re-run of an interrupted start resumes its own epoch, and only its own.
        IF new_epoch IS NOT DISTINCT FROM current_epoch THEN
            RETURN current_seq;
        END IF;
        RAISE EXCEPTION 'another epoch is restoring' USING ERRCODE = 'SPA02';
    END IF;
    IF (current_state, target) NOT IN (
        ('CLOSED', 'RESTORING'), ('RESTORING', 'OPEN'), ('OPEN', 'CLOSING'), ('CLOSING', 'CLOSED')
    ) THEN
        RAISE EXCEPTION 'window transition % to % is not allowed', current_state, target
            USING ERRCODE = 'SPA02';
    END IF;
    IF target = 'RESTORING' THEN
        -- Version 7 ids order by time: a restore's epoch is newer than every earlier one.
        IF new_epoch IS NULL OR new_epoch <= current_epoch
                OR substr(new_epoch::text, 15, 1) <> '7' THEN
            RAISE EXCEPTION 'a restore needs a new UUID version 7 epoch' USING ERRCODE = 'SPA02';
        END IF;
    ELSIF new_epoch IS DISTINCT FROM current_epoch THEN
        RAISE EXCEPTION 'the epoch changes only when a restore begins' USING ERRCODE = 'SPA02';
    END IF;
    UPDATE spa.window_state
        SET state = target, epoch = new_epoch, seq = current_seq + 1,
            changed_at = clock_timestamp(), changed_by = session_user;
    RETURN current_seq + 1;
END;
$$
"""

ADMIT = f"""
CREATE FUNCTION spa.window_admit(startup boolean)
RETURNS text LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
DECLARE
    current_state text;
BEGIN
    -- Held to the end of the caller's transaction: a transition waits for it.
    PERFORM pg_advisory_xact_lock_shared({WINDOW_LOCK_KEY});
    SELECT w.state INTO current_state FROM spa.window_state AS w;
    IF current_state = 'OPEN'
            OR (startup AND current_state = 'RESTORING'
                AND session_user IN ('spa_worker', 'spa_dispatcher')) THEN
        RETURN current_state;
    END IF;
    RAISE EXCEPTION 'the window is %', coalesce(current_state, 'unknown') USING ERRCODE = 'SPA03';
END;
$$
"""

FUNCTIONS = [
    TRANSITION,
    ADMIT,
    "REVOKE ALL ON FUNCTION spa.window_transition(bigint, text, uuid) FROM PUBLIC",
    "REVOKE ALL ON FUNCTION spa.window_admit(boolean) FROM PUBLIC",
    f"GRANT EXECUTE ON FUNCTION spa.window_admit(boolean) TO {RUNTIME}",
    # Hand both functions to their NOLOGIN owner (the 0001 pattern).
    "GRANT CREATE ON SCHEMA spa TO spa_window_owner",
    "ALTER FUNCTION spa.window_transition(bigint, text, uuid) OWNER TO spa_window_owner",
    "ALTER FUNCTION spa.window_admit(boolean) OWNER TO spa_window_owner",
    "REVOKE CREATE ON SCHEMA spa FROM spa_window_owner",
    # Granted by the new owner: a change of owner hands the old owner's own rights over,
    # so a grant the migrator made to itself before the hand-over wouldn't survive it.
    "SET ROLE spa_window_owner",
    "GRANT EXECUTE ON FUNCTION spa.window_transition(bigint, text, uuid) TO spa_migrator",
    "RESET ROLE",
]

CHECKPOINT = [
    statement
    for schema in SCHEMAS
    for statement in (
        f"GRANT USAGE ON SCHEMA {schema} TO spa_checkpoint",
        f"GRANT SELECT ON ALL TABLES IN SCHEMA {schema} TO spa_checkpoint",
        f"GRANT SELECT ON ALL SEQUENCES IN SCHEMA {schema} TO spa_checkpoint",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator IN SCHEMA {schema} "
        "GRANT SELECT ON TABLES TO spa_checkpoint",
        f"ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator IN SCHEMA {schema} "
        "GRANT SELECT ON SEQUENCES TO spa_checkpoint",
    )
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the window state, its functions, and the checkpoint role's reads."""
    _execute([*TABLE, *FUNCTIONS, *CHECKPOINT])


def downgrade() -> None:
    """Remove what ``upgrade`` added."""
    _execute(
        [
            *(
                statement
                for schema in SCHEMAS
                for statement in (
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator IN SCHEMA {schema} "
                    "REVOKE SELECT ON SEQUENCES FROM spa_checkpoint",
                    f"ALTER DEFAULT PRIVILEGES FOR ROLE spa_migrator IN SCHEMA {schema} "
                    "REVOKE SELECT ON TABLES FROM spa_checkpoint",
                    f"REVOKE SELECT ON ALL SEQUENCES IN SCHEMA {schema} FROM spa_checkpoint",
                    f"REVOKE SELECT ON ALL TABLES IN SCHEMA {schema} FROM spa_checkpoint",
                    f"REVOKE USAGE ON SCHEMA {schema} FROM spa_checkpoint",
                )
            ),
            # Only the owner can drop the functions; the migrator enters it briefly.
            "SET ROLE spa_window_owner",
            "DROP FUNCTION spa.window_admit(boolean)",
            "DROP FUNCTION spa.window_transition(bigint, text, uuid)",
            "RESET ROLE",
            "DROP TABLE spa.window_state",
            "REVOKE USAGE ON SCHEMA spa FROM spa_window_owner",
        ]
    )
