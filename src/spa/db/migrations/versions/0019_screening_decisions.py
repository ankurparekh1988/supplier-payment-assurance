"""Officer and PSC evidence, and human decisions on screening cases (SPA-19, SPA-20).

Revision ID: 0019
Revises: 0018

``screening_decision`` is a compliance reviewer's disposition of one case at one
evidence version: Confirmed or False positive, a comment, who and when, and the
request's idempotency key. It is SCREENING-class tenant data, insert-only, one per case
version, and it is the decision's only record (the audit log is not restricted).

A decision sets the case's status and nothing else, so the case guard now allows two
changes only: a moved head (version up by one, status back to OPEN) or an OPEN case
taking the status of a decision recorded for its current version.

A related hit keeps the subject's standing as the register reports it: the role in
``relationship``, the natures of control in ``control_band`` and the appointed or
notified date in ``source_date``. A result records the linked company its related check
read, so a later link to another company is a re-run.

The app reads the screening tables, inserts decisions and sets case status, under the
same forced RLS: its tenant only, and only with the screening permission. It also reads
the columns behind ``payment_supplier``, so a case shows the supplier's payments on or
after the designation when it is read.
"""

# Statements are built only from the constants below, never from input.
# ruff: noqa: S608
from alembic import op

from spa.db.rls import classification_column, classification_policy, forced_rls, tenant_policy

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None

DECISION_TABLE = f"""CREATE TABLE spa.screening_decision (
    tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
    id uuid NOT NULL,
    case_id uuid NOT NULL,
    case_version integer NOT NULL CHECK (case_version >= 1),
    hit_id uuid NOT NULL,
    decision text NOT NULL CHECK (decision IN ('CONFIRMED', 'FALSE_POSITIVE')),
    comment text NOT NULL CHECK (char_length(comment) <= 2000 AND btrim(comment) <> ''),
    actor_pseudonym text NOT NULL CHECK (actor_pseudonym ~ '^s1:[A-Za-z0-9_-]{{43}}$'),
    actor_role text NOT NULL CHECK (actor_role = 'compliance_reviewer'),
    idempotency_key uuid NOT NULL,
    request_digest text NOT NULL CHECK (request_digest ~ '^[0-9a-f]{{64}}$'),
    decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
    {classification_column()},
    CHECK (restricted_class = 'SCREENING'),
    PRIMARY KEY (tenant_id, id),
    -- One decision per evidence version; a moved head reopens the case for another.
    UNIQUE (tenant_id, case_id, case_version),
    UNIQUE (tenant_id, actor_pseudonym, idempotency_key),
    FOREIGN KEY (tenant_id, hit_id, case_id)
        REFERENCES spa.screening_hit (tenant_id, id, case_id)
)"""

COLUMNS = [
    "ALTER TABLE spa.screening_result ADD COLUMN company_number text "
    "CHECK (company_number ~ '^[A-Z0-9]{8}$')",
    "ALTER TABLE spa.screening_hit ADD COLUMN control_band text[] NOT NULL DEFAULT '{}' "
    "CHECK (cardinality(control_band) <= 20)",
    "ALTER TABLE spa.screening_hit ADD COLUMN source_date date",
    "ALTER TABLE spa.screening_hit ADD CONSTRAINT screening_hit_relationship "
    "CHECK ((subject_kind = 'SUPPLIER') = (relationship IS NULL))",
]

GUARD = """CREATE OR REPLACE FUNCTION spa.guard_screening_case() RETURNS trigger
    LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
    BEGIN
        IF NEW.version = OLD.version + 1 AND NEW.status = 'OPEN' THEN
            RETURN NEW;  -- a moved head, which reopens the case
        END IF;
        IF NEW.version = OLD.version AND NEW.head_hit_id = OLD.head_hit_id
            AND OLD.status = 'OPEN' AND NEW.status IN ('CONFIRMED', 'FALSE_POSITIVE')
            AND EXISTS (SELECT 1 FROM spa.screening_decision d
                        WHERE d.tenant_id = NEW.tenant_id AND d.case_id = NEW.id
                          AND d.case_version = NEW.version AND d.decision = NEW.status) THEN
            RETURN NEW;  -- the decision recorded for this version
        END IF;
        RAISE EXCEPTION 'screening_case: a moved head or a recorded decision only';
    END
$$"""

# 0018's guard, restored on downgrade with its body exactly as it was.
PREVIOUS_GUARD = """CREATE OR REPLACE FUNCTION spa.guard_screening_case() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.version <> OLD.version + 1 THEN
                RAISE EXCEPTION 'screening_case: the version moves by one';
            END IF;
            RETURN NEW;
        END
    $$"""

DECISION_INSERT = (
    "tenant_id, id, case_id, case_version, hit_id, decision, comment, actor_pseudonym, "
    "actor_role, idempotency_key, request_digest, restricted_class"
)
_READ = ("screening_run", "screening_result", "screening_case", "screening_hit",
         "screening_decision")  # fmt: skip

# The columns the payment_supplier view chain reads (all security_invoker).
_PAYMENT_PATH = {
    "import_run": "tenant_id, source, period, manifest_id, observation_seq",
    "source_manifest": "tenant_id, id, status, raw_disposition",
    "supplier_resolution": "tenant_id, manifest_id, rule_version",
    "supplier_key": "tenant_id, rule_version, name_key, exclusion",
    "supplier_alias": "exclusion",
}
_PAYMENT_VIEWS = "spa.month_current_version, spa.current_payment, spa.payment_supplier"

GRANTS = [
    "GRANT INSERT (company_number) ON spa.screening_result TO spa_worker",
    "GRANT INSERT (control_band, source_date) ON spa.screening_hit TO spa_worker",
    f"GRANT SELECT ON {', '.join(f'spa.{t}' for t in _READ)} TO spa_app",
    f"GRANT INSERT ({DECISION_INSERT}) ON spa.screening_decision TO spa_app",
    "GRANT UPDATE (status) ON spa.screening_case TO spa_app",
    f"GRANT SELECT ON {_PAYMENT_VIEWS} TO spa_app",
    *(f"GRANT SELECT ({cols}) ON spa.{t} TO spa_app" for t, cols in _PAYMENT_PATH.items()),
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the decision table and evidence columns; let the app read and decide."""
    _execute(
        [
            DECISION_TABLE,
            *COLUMNS,
            GUARD,
            "CREATE TRIGGER screening_decision_immutable BEFORE UPDATE OR DELETE ON "
            "spa.screening_decision FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
            "CREATE TRIGGER screening_decision_no_truncate BEFORE TRUNCATE ON "
            "spa.screening_decision FOR EACH STATEMENT EXECUTE FUNCTION "
            "spa.reject_outcome_change()",
            *forced_rls("spa.screening_decision"),
            tenant_policy("spa.screening_decision"),
            classification_policy("spa.screening_decision"),
            *GRANTS,
        ]
    )


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse if any decision exists."""
    _execute(
        [
            "ALTER TABLE spa.screening_decision ADD CONSTRAINT "
            "screening_decision_downgrade_refused CHECK (false)",
            "REVOKE UPDATE (status) ON spa.screening_case FROM spa_app",
            f"REVOKE SELECT ON {_PAYMENT_VIEWS} FROM spa_app",
            *(f"REVOKE SELECT ({c}) ON spa.{t} FROM spa_app" for t, c in _PAYMENT_PATH.items()),
            "REVOKE SELECT ON spa.screening_run, spa.screening_result, spa.screening_case, "
            "spa.screening_hit FROM spa_app",
            "DROP TABLE spa.screening_decision",
            PREVIOUS_GUARD,
            "ALTER TABLE spa.screening_hit DROP CONSTRAINT screening_hit_relationship",
            "ALTER TABLE spa.screening_hit DROP COLUMN source_date",
            "ALTER TABLE spa.screening_hit DROP COLUMN control_band",
            "ALTER TABLE spa.screening_result DROP COLUMN company_number",
        ]
    )
