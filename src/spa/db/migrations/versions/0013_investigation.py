"""Investigations: one row per case, waiting in priority order, one in flight per tenant.

Revision ID: 0013
Revises: 0012

Waiting investigations stay here with no outbox event; only the one selected for a
tenant gets one. The database itself allows at most one in flight per tenant (a partial
unique index), and ``selected_outbox_id`` names the outbox row that currently owns the
run, so a stale or replayed event can't change it. Each accepted request key is kept,
insert-only, against the case and run it created, so a retry however late replays and
never starts a run. The rows follow the tenant template:
forced RLS, the member-or-service restriction, and the class inherited from its case
through a composite foreign key. The admin's recovery reads only ``subject_id`` more,
to finish an investigation whose task an admin failure made DEAD.
"""

from alembic import op

from spa.db.rls import classification_column, classification_policy, forced_rls, tenant_policy

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

STATES = (
    "'QUEUED', 'RUNNING', 'DRAFTED', 'INCOMPLETE', 'FAILED', 'DEFERRED_BUDGET', 'DEFERRED_DISABLED'"
)
CODE = "^[a-z][a-z0-9_]{0,63}$"
MEMBER_ONLY = (
    "CREATE POLICY case_member_only ON spa.{t} AS RESTRICTIVE FOR ALL "
    "TO PUBLIC USING (current_setting('app.auth_mode', true) IN ('member', 'service')) "
    "WITH CHECK (current_setting('app.auth_mode', true) IN ('member', 'service'))"
)

TABLES = [
    # The investigation inherits its case's class through this key.
    "ALTER TABLE spa.review_case ADD CONSTRAINT review_case_class_key "
    "UNIQUE (tenant_id, id, restricted_class)",
    f"""CREATE TABLE spa.investigation (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        case_id uuid NOT NULL,
        state text NOT NULL CHECK (state IN ({STATES})),
        run_no integer NOT NULL CHECK (run_no >= 1),
        attempt smallint NOT NULL CHECK (attempt BETWEEN 0 AND 2),
        in_flight boolean NOT NULL DEFAULT false,
        selected_outbox_id uuid,
        reason_code text CHECK (reason_code ~ '{CODE}'),
        severity_rank smallint NOT NULL CHECK (severity_rank BETWEEN 0 AND 2),
        exposure numeric(20,2) NOT NULL CHECK (exposure > -1e17 AND exposure < 1e17),
        requester_directory uuid NOT NULL,
        requester_oid uuid NOT NULL,
        requested_by_pseudonym text NOT NULL CHECK (length(requested_by_pseudonym) <= 128),
        requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        version integer NOT NULL DEFAULT 1 CHECK (version >= 1),
        {classification_column()},
        -- As for cases today. Screening investigations need the worker's contexts to hold
        -- the screening permission first; the screening PR lifts both together.
        CHECK (restricted_class = 'STANDARD'),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, case_id),
        UNIQUE (tenant_id, id, case_id, restricted_class),
        FOREIGN KEY (tenant_id, case_id, restricted_class)
            REFERENCES spa.review_case (tenant_id, id, restricted_class),
        -- Only a waiting or running investigation holds the slot, and it names its owner.
        CHECK (NOT in_flight OR state IN ('QUEUED', 'RUNNING')),
        CHECK (state <> 'RUNNING' OR in_flight),
        CHECK (in_flight = (selected_outbox_id IS NOT NULL)),
        CHECK ((state IN ('QUEUED', 'RUNNING', 'DRAFTED')) = (reason_code IS NULL))
    )""",
    f"""CREATE TABLE spa.investigation_request (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        requester_directory uuid NOT NULL,
        requester_oid uuid NOT NULL,
        request_key uuid NOT NULL,
        investigation_id uuid NOT NULL,
        case_id uuid NOT NULL,
        run_no integer NOT NULL CHECK (run_no >= 1),
        requested_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        PRIMARY KEY (tenant_id, requester_directory, requester_oid, request_key),
        UNIQUE (tenant_id, investigation_id, run_no),
        FOREIGN KEY (tenant_id, investigation_id, case_id, restricted_class)
            REFERENCES spa.investigation (tenant_id, id, case_id, restricted_class)
    )""",
    *(
        f"CREATE TRIGGER investigation_request_{name} BEFORE {event} "
        f"ON spa.investigation_request FOR EACH {each} "
        "EXECUTE FUNCTION spa.reject_outcome_change()"
        for name, event, each in (
            ("immutable", "UPDATE OR DELETE", "ROW"),
            ("no_truncate", "TRUNCATE", "STATEMENT"),
        )
    ),
    "CREATE UNIQUE INDEX investigation_one_in_flight ON spa.investigation (tenant_id) "
    "WHERE in_flight",
    # Selection order: screening first, then severity, exposure (largest first), oldest.
    "CREATE INDEX investigation_waiting ON spa.investigation "
    "(tenant_id, (restricted_class = 'SCREENING') DESC, severity_rank, exposure DESC, "
    "requested_at, id) WHERE state = 'QUEUED' AND NOT in_flight",
    "CREATE TRIGGER investigation_no_delete BEFORE DELETE ON spa.investigation "
    "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
    "CREATE TRIGGER investigation_no_truncate BEFORE TRUNCATE ON spa.investigation "
    "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
]

SECURITY = [
    statement
    for table in ("investigation", "investigation_request")
    for statement in (
        *forced_rls(f"spa.{table}"),
        tenant_policy(f"spa.{table}"),
        MEMBER_ONLY.format(t=table),
        classification_policy(f"spa.{table}"),
    )
]

APP_INSERT = (
    "tenant_id, id, case_id, state, run_no, attempt, in_flight, selected_outbox_id, "
    "severity_rank, exposure, requester_directory, requester_oid, requested_by_pseudonym, "
    "restricted_class"
)
APP_UPDATE = (
    "state, run_no, attempt, in_flight, selected_outbox_id, reason_code, severity_rank, "
    "exposure, requester_directory, requester_oid, requested_by_pseudonym, requested_at, "
    "updated_at, version"
)
APP_KEY_INSERT = (
    "tenant_id, requester_directory, requester_oid, request_key, investigation_id, case_id, "
    "run_no, restricted_class"
)
WORKER_UPDATE = "state, attempt, in_flight, selected_outbox_id, reason_code, updated_at, version"

GRANTS = [
    f"GRANT SELECT, INSERT ({APP_INSERT}) ON spa.investigation TO spa_app",
    f"GRANT UPDATE ({APP_UPDATE}) ON spa.investigation TO spa_app",
    f"GRANT SELECT, INSERT ({APP_KEY_INSERT}) ON spa.investigation_request TO spa_app",
    "GRANT SELECT ON spa.investigation TO spa_worker",
    f"GRANT UPDATE ({WORKER_UPDATE}) ON spa.investigation TO spa_worker",
    # Admin failure: which investigation a task names, to finish it when it goes DEAD.
    "GRANT SELECT (subject_id) ON spa.outbox TO spa_app",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the investigation and request-key tables, the slot index, policies and grants."""
    _execute([*TABLES, *SECURITY, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse while any investigation exists."""
    _execute(
        [
            # Each refuses while its table holds a row, and the whole downgrade rolls back.
            "ALTER TABLE spa.investigation_request "
            "ADD CONSTRAINT investigation_request_downgrade_refused CHECK (false)",
            "ALTER TABLE spa.investigation ADD CONSTRAINT investigation_downgrade_refused "
            "CHECK (false)",
            "REVOKE SELECT (subject_id) ON spa.outbox FROM spa_app",
            "DROP TABLE spa.investigation_request, spa.investigation",
            "ALTER TABLE spa.review_case DROP CONSTRAINT review_case_class_key",
        ]
    )
