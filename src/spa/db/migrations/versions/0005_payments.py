"""Payments: normalized outcomes, exact reconciliation and the observation order.

Revision ID: 0005
Revises: 0004

Each staged record of a version becomes exactly one outcome: a ``payment`` or a
``payment_rejection``. Outcomes can be written only while their version is STAGED and
within its deadline, and they commit only together with the version's move to VERIFIED,
which proves, by counting in the same transaction, that the staged records and the
outcomes match one to one, record and line alike. Outcomes never change afterwards.

Successful import runs get an observation ordinal, assigned under the period lock, so
"the latest observation" is the order runs actually finished in, not a timestamp. The
views answer which version of each month is current; they are the worker's alone.

These are the schema's rules for the worker's own code, not isolation from a hostile
worker, which holds direct table grants. Existing data can't be ordered or reconciled
after the fact, so both directions refuse a database that already holds it.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

import importlib.util
from pathlib import Path

from alembic import op

from spa.db.rls import engagement_policy, forced_rls, tenant_policy

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None

_SUCCESS = "('STAGED_NEW_VERSION', 'SAME_VERSION', 'NOT_MODIFIED')"
_TEXT = "text CHECK (char_length({0}) BETWEEN 1 AND 500)"
_SOURCE = "source text NOT NULL CHECK (source ~ '^[a-z][a-z0-9-]{0,31}$')"
_PERIOD = "period date NOT NULL CHECK (period = date_trunc('month', period)::date)"
_FIELDS = ("supplier_name", "expense_type", "reference", "service_area", "purpose")
NORMALIZER = "~ '^[a-z][a-z0-9-]{0,31}/[0-9]{1,6}$'"

# Which field each rejection code can name: a closed matrix. IS TRUE, because a NULL
# field would otherwise make a field-level branch unknown, which a CHECK accepts.
_CODES = (
    "((code IN ('WRONG_FIELD_COUNT', 'EMPTY_RECORD') AND field IS NULL)"
    " OR (code = 'MISSING_VALUE' AND field IN ('amount', 'payment_date', 'card_payment'))"
    " OR (code = 'INVALID_FORMAT' AND field IN ('amount', 'payment_date', 'irrecoverable_vat'))"
    " OR (code = 'OUT_OF_RANGE' AND field IN ('amount', 'irrecoverable_vat'))"
    " OR (code = 'INVALID_VALUE' AND field = 'card_payment')"
    " OR (code = 'TOO_LONG' AND field IN "
    "('supplier_name', 'expense_type', 'reference', 'service_area', 'purpose'))) IS TRUE"
)

ORDER = [
    # Refuses existing successful runs: their real order can't be proven now.
    "ALTER TABLE spa.import_run ADD COLUMN observation_seq bigint CHECK (observation_seq > 0)",
    "ALTER TABLE spa.import_run ADD CONSTRAINT import_run_observation_seq "
    f"CHECK ((outcome IN {_SUCCESS}) = (observation_seq IS NOT NULL))",
    "ALTER TABLE spa.import_run ADD CONSTRAINT import_run_observation_unique "
    "UNIQUE (tenant_id, source, period, observation_seq)",
    # The normalizer is part of the verification evidence: all or nothing, then final.
    "ALTER TABLE spa.source_manifest ADD COLUMN normalizer_version text "
    f"CHECK (normalizer_version {NORMALIZER})",
    "ALTER TABLE spa.source_manifest ADD CONSTRAINT source_manifest_normalizer "
    "CHECK ((verified_at IS NULL) = (normalizer_version IS NULL))",
]

TABLES = [
    f"""CREATE TABLE spa.payment (
        id uuid NOT NULL,
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        manifest_id uuid NOT NULL,
        {_SOURCE},
        {_PERIOD},
        record_number integer NOT NULL CHECK (record_number BETWEEN 1 AND 100000),
        line_number integer NOT NULL CHECK (line_number > record_number),
        supplier_status text NOT NULL CHECK (supplier_status IN ('NAMED', 'BLANK', 'REDACTED')),
        supplier_name {_TEXT.format("supplier_name")},
        amount numeric(14,2) NOT NULL CHECK (amount <> 'NaN'),
        amount_basis text NOT NULL CHECK (amount_basis IN ('net', 'gross', 'as_published')),
        payment_date date NOT NULL,
        expense_type {_TEXT.format("expense_type")},
        reference {_TEXT.format("reference")},
        irrecoverable_vat numeric(14,2) CHECK (irrecoverable_vat <> 'NaN'),
        card_payment boolean,
        service_area {_TEXT.format("service_area")},
        purpose {_TEXT.format("purpose")},
        -- One random-key index, not two: later evidence refers to (tenant_id, id).
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, manifest_id, record_number),
        -- The payment's source and month are its version's, by key.
        FOREIGN KEY (tenant_id, manifest_id, source, period)
            REFERENCES spa.source_manifest (tenant_id, id, source, period),
        -- A name only when the publisher gave one; never for blank or redacted.
        CHECK ((supplier_status = 'NAMED') = (supplier_name IS NOT NULL)),
        -- Leeds doesn't state net or gross, and publishes the card flag on every row.
        CHECK (source <> 'leeds-spending'
               OR (amount_basis = 'as_published' AND card_payment IS NOT NULL))
    )""",
    f"""CREATE TABLE spa.payment_rejection (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        manifest_id uuid NOT NULL,
        record_number integer NOT NULL CHECK (record_number BETWEEN 1 AND 100000),
        line_number integer NOT NULL CHECK (line_number > record_number),
        code text NOT NULL,
        field text,
        -- Provenance, not content: tenant, source, month, file hash and record number.
        source_fingerprint text NOT NULL CHECK (source_fingerprint ~ '^[0-9a-f]{{64}}$'),
        PRIMARY KEY (tenant_id, manifest_id, record_number),
        FOREIGN KEY (tenant_id, manifest_id) REFERENCES spa.source_manifest (tenant_id, id),
        CHECK ({_CODES})
    )""",
    # One row per version whose outcomes were written, added by the outcome tables' own
    # insert guard in the same transaction. Its deferred check is what makes outcomes
    # commit only with their version's verification: once per version, not per row.
    """CREATE TABLE spa.normalized_version (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        manifest_id uuid NOT NULL,
        PRIMARY KEY (tenant_id, manifest_id),
        FOREIGN KEY (tenant_id, manifest_id) REFERENCES spa.source_manifest (tenant_id, id)
    )""",
]

GUARDS = [
    # 0004's rules, unchanged, plus: the normalizer is part of the final evidence, and
    # STAGED -> VERIFIED proves the outcomes match the staged records one to one.
    """CREATE OR REPLACE FUNCTION spa.guard_source_manifest() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            staged bigint;
            low integer;
            high integer;
        BEGIN
            IF OLD.status = 'RAW_DELETED'
               OR (OLD.status = 'VERIFIED' AND NEW.status = 'STAGED') THEN
                RAISE EXCEPTION 'source_manifest % can''t go from % to %',
                    OLD.id, OLD.status, NEW.status;
            END IF;
            IF OLD.status = 'VERIFIED'
               AND (NEW.verified_at, NEW.rows_normalized, NEW.rows_rejected,
                    NEW.normalizer_version)
                   IS DISTINCT FROM (OLD.verified_at, OLD.rows_normalized, OLD.rows_rejected,
                                     OLD.normalizer_version) THEN
                RAISE EXCEPTION 'source_manifest % verification is final', OLD.id;
            END IF;
            IF OLD.status = 'STAGED' AND NEW.status = 'VERIFIED'
               AND clock_timestamp() >= OLD.raw_delete_by THEN
                RAISE EXCEPTION 'source_manifest % expired before verification', OLD.id;
            END IF;
            IF NEW.raw_disposition = 'VERIFIED_DELETED' AND OLD.status <> 'VERIFIED' THEN
                RAISE EXCEPTION 'source_manifest % wasn''t verified', OLD.id;
            END IF;
            IF NEW.status = 'RAW_DELETED' AND EXISTS (
                SELECT 1 FROM spa.raw_row r
                 WHERE r.tenant_id = OLD.tenant_id AND r.manifest_id = OLD.id) THEN
                RAISE EXCEPTION 'source_manifest % still holds rows', OLD.id;
            END IF;
            IF OLD.status = 'STAGED' AND NEW.status = 'VERIFIED' THEN
                -- Staging is complete: exactly the record numbers 1..N (the key is unique).
                SELECT count(*), min(record_number), max(record_number)
                  INTO staged, low, high
                  FROM spa.raw_row WHERE tenant_id = OLD.tenant_id AND manifest_id = OLD.id;
                IF staged <> OLD.rows_staged OR (staged > 0 AND (low <> 1 OR high <> staged)) THEN
                    RAISE EXCEPTION 'source_manifest % staging is incomplete', OLD.id;
                END IF;
                IF (SELECT count(*) FROM spa.payment
                     WHERE tenant_id = OLD.tenant_id AND manifest_id = OLD.id)
                       IS DISTINCT FROM NEW.rows_normalized::bigint
                   OR (SELECT count(*) FROM spa.payment_rejection
                        WHERE tenant_id = OLD.tenant_id AND manifest_id = OLD.id)
                       IS DISTINCT FROM NEW.rows_rejected::bigint THEN
                    RAISE EXCEPTION 'source_manifest % outcome counts don''t match', OLD.id;
                END IF;
                -- One grouped pass, whatever the planner knows about rows written in
                -- this transaction: each staged (record, line) counts +1 and each outcome
                -- -1, so any non-zero group is a missing, extra, doubled or misplaced
                -- outcome. With the complete staging above, that is a one-to-one match.
                IF EXISTS (
                    SELECT 1 FROM (
                        SELECT record_number, line_number, 1 AS weight FROM spa.raw_row
                         WHERE tenant_id = OLD.tenant_id AND manifest_id = OLD.id
                        UNION ALL
                        SELECT record_number, line_number, -1 FROM spa.payment
                         WHERE tenant_id = OLD.tenant_id AND manifest_id = OLD.id
                        UNION ALL
                        SELECT record_number, line_number, -1 FROM spa.payment_rejection
                         WHERE tenant_id = OLD.tenant_id AND manifest_id = OLD.id) AS o
                     GROUP BY record_number, line_number HAVING sum(weight) <> 0) THEN
                    RAISE EXCEPTION 'source_manifest % outcomes don''t match its staged records',
                        OLD.id;
                END IF;
            END IF;
            RETURN NEW;
        END
    $$""",
    # Outcomes are written only while their version is STAGED and within its deadline.
    # Once per insert statement, over the statement's rows. The version row is locked
    # first, until commit: a second writer waits for the first to commit, then sees its
    # verification and is refused; verification never runs beside another writer's
    # uncommitted outcomes. The check below reads after the lock, with a new snapshot.
    """CREATE FUNCTION spa.guard_outcome() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            PERFORM 1 FROM spa.source_manifest m
             WHERE (m.tenant_id, m.id) IN (SELECT tenant_id, manifest_id FROM added)
             ORDER BY m.tenant_id, m.id
               FOR NO KEY UPDATE OF m;
            IF EXISTS (
                SELECT 1 FROM (SELECT DISTINCT tenant_id, manifest_id FROM added) AS a
                  LEFT JOIN spa.source_manifest m
                    ON m.tenant_id = a.tenant_id AND m.id = a.manifest_id
                 WHERE m.id IS NULL OR m.status <> 'STAGED'
                    OR clock_timestamp() >= m.raw_delete_by) THEN
                RAISE EXCEPTION 'outcomes can only be added to a staged, unexpired version';
            END IF;
            INSERT INTO spa.normalized_version (tenant_id, manifest_id)
                SELECT DISTINCT tenant_id, manifest_id FROM added ON CONFLICT DO NOTHING;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_outcome() FROM PUBLIC",
    # At commit, every version that gained outcomes must be VERIFIED: outcomes never
    # commit without the transition that reconciled them. A key lookup per version (the
    # constraint trigger is on normalized_version); the reconciliation runs at the
    # transition itself.
    """CREATE FUNCTION spa.require_verified() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM spa.source_manifest m
                 WHERE m.tenant_id = NEW.tenant_id AND m.id = NEW.manifest_id
                   AND m.status = 'VERIFIED') THEN
                RAISE EXCEPTION 'outcomes commit only with their version''s verification';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.require_verified() FROM PUBLIC",
    """CREATE FUNCTION spa.reject_outcome_change() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            RAISE EXCEPTION '% is immutable', TG_TABLE_NAME;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.reject_outcome_change() FROM PUBLIC",
]


def _immutable(table: str, name: str) -> list[str]:
    return [
        f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        f"CREATE TRIGGER {name}_no_truncate BEFORE TRUNCATE ON {table} "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]


def _outcome(table: str, name: str) -> list[str]:
    return [
        f"CREATE TRIGGER {name}_staged AFTER INSERT ON {table} REFERENCING NEW TABLE AS added "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.guard_outcome()",
        *_immutable(table, name),
    ]


COMMIT_GUARD = [
    "CREATE CONSTRAINT TRIGGER normalized_version_verified AFTER INSERT "
    "ON spa.normalized_version DEFERRABLE INITIALLY DEFERRED "
    "FOR EACH ROW EXECUTE FUNCTION spa.require_verified()",
    *_immutable("spa.normalized_version", "normalized_version"),
]


_PAYMENT_COLUMNS = (
    "p.id, p.tenant_id, p.manifest_id, p.source, p.period, p.record_number, p.line_number, "
    "p.supplier_status, p.supplier_name, p.amount, p.amount_basis, p.payment_date, "
    "p.expense_type, p.reference, p.irrecoverable_vat, p.card_payment, p.service_area, "
    "p.purpose"
)

VIEWS = [
    # Each month's current version: the latest successful observation, by the ordinal.
    # Unverified is PENDING and expired-unverified UNAVAILABLE: never an older version.
    """CREATE VIEW spa.month_current_version WITH (security_invoker = true) AS
        SELECT DISTINCT ON (r.tenant_id, r.source, r.period)
               r.tenant_id, r.source, r.period, r.manifest_id, r.observation_seq,
               CASE WHEN m.status = 'VERIFIED' OR m.raw_disposition = 'VERIFIED_DELETED'
                    THEN 'CURRENT'
                    WHEN m.status = 'STAGED' THEN 'PENDING'
                    ELSE 'UNAVAILABLE' END AS state
          FROM spa.import_run r
          JOIN spa.source_manifest m ON m.tenant_id = r.tenant_id AND m.id = r.manifest_id
         WHERE r.observation_seq IS NOT NULL
         ORDER BY r.tenant_id, r.source, r.period, r.observation_seq DESC""",
    f"""CREATE VIEW spa.current_payment WITH (security_invoker = true) AS
        SELECT {_PAYMENT_COLUMNS}
          FROM spa.payment p
          JOIN spa.month_current_version v
            ON v.tenant_id = p.tenant_id AND v.manifest_id = p.manifest_id
         WHERE v.state = 'CURRENT'""",
    # Sign-aware: a large credit counts. Coverage differs by council (data-sources.md).
    """CREATE VIEW spa.payment_500 WITH (security_invoker = true) AS
        SELECT * FROM spa.current_payment WHERE abs(amount) >= 500.00""",
    "COMMENT ON VIEW spa.payment_500 IS 'Current payments of 500.00 or more either way. "
    "Incomplete across councils: Leeds publishes all, Camden over 500, Kent over 250 net.'",
]

PAYMENT_INSERT = (
    "id, tenant_id, manifest_id, source, period, record_number, line_number, supplier_status, "
    "supplier_name, amount, amount_basis, payment_date, expense_type, reference, "
    "irrecoverable_vat, card_payment, service_area, purpose"
)
REJECTION_INSERT = (
    "tenant_id, manifest_id, record_number, line_number, code, field, source_fingerprint"
)

GRANTS = [
    "GRANT UPDATE (observation_seq) ON spa.import_run TO spa_worker",
    "GRANT UPDATE (normalizer_version) ON spa.source_manifest TO spa_worker",
    f"GRANT SELECT, INSERT ({PAYMENT_INSERT}) ON spa.payment TO spa_worker",
    f"GRANT SELECT, INSERT ({REJECTION_INSERT}) ON spa.payment_rejection TO spa_worker",
    "GRANT SELECT, INSERT ON spa.normalized_version TO spa_worker",
    # The auditor-scoped read: the base table under its engagement policy. Nothing else.
    "GRANT SELECT ON spa.payment TO spa_app",
    "GRANT SELECT ON spa.month_current_version, spa.current_payment, spa.payment_500 TO spa_worker",
]

# Refusals for downgrade: a CHECK that any existing row would violate. Validation sees
# every row whatever row-level security hides, so populated outcomes are never dropped.
_KEEP = [
    "ALTER TABLE spa.payment ADD CONSTRAINT payment_downgrade_refused CHECK (false)",
    "ALTER TABLE spa.payment_rejection ADD CONSTRAINT payment_rejection_downgrade_refused "
    "CHECK (false)",
    "ALTER TABLE spa.normalized_version ADD CONSTRAINT normalized_version_downgrade_refused "
    "CHECK (false)",
    "ALTER TABLE spa.source_manifest ADD CONSTRAINT source_manifest_downgrade_refused "
    "CHECK (normalizer_version IS NULL)",
    "ALTER TABLE spa.import_run ADD CONSTRAINT import_run_downgrade_refused "
    "CHECK (observation_seq IS NULL)",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def _previous_guard() -> str:
    # 0004's exact function, read from its own module rather than retyped.
    path = Path(__file__).with_name("0004_ingestion.py")
    spec = importlib.util.spec_from_file_location("spa_migration_0004", path)
    if spec is None or spec.loader is None:
        raise RuntimeError("migration 0004 not found")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    prefix = "CREATE FUNCTION spa.guard_source_manifest()"
    [statement] = [s for s in module.SCHEMA if s.startswith(prefix)]
    return "CREATE OR REPLACE FUNCTION" + str(statement).removeprefix("CREATE FUNCTION")


def upgrade() -> None:
    """Add the observation order, the outcome tables, their guards, views and grants."""
    security: list[str] = []
    for table in ("spa.payment", "spa.payment_rejection", "spa.normalized_version"):
        security += [*forced_rls(table), tenant_policy(table)]
    security.append(engagement_policy("spa.payment", "payment", "payment_date"))
    _execute(
        [
            *ORDER,
            *TABLES,
            *GUARDS,
            *_outcome("spa.payment", "payment"),
            *_outcome("spa.payment_rejection", "payment_rejection"),
            *COMMIT_GUARD,
            *security,
            *VIEWS,
            *GRANTS,
        ]
    )


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse if any outcome or ordinal exists."""
    _execute(
        [
            *_KEEP,
            "DROP VIEW spa.payment_500",
            "DROP VIEW spa.current_payment",
            "DROP VIEW spa.month_current_version",
            "DROP TABLE spa.payment_rejection",
            "DROP TABLE spa.payment",
            "DROP TABLE spa.normalized_version",
            "DROP FUNCTION spa.reject_outcome_change()",
            "DROP FUNCTION spa.require_verified()",
            "DROP FUNCTION spa.guard_outcome()",
            _previous_guard(),
            "ALTER TABLE spa.source_manifest DROP COLUMN normalizer_version",
            "ALTER TABLE spa.import_run DROP COLUMN observation_seq",
        ]
    )
