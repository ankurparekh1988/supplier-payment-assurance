"""UK Sanctions List versions and direct screening (SPA-17, SPA-18).

Revision ID: 0018
Revises: 0017

The list is public reference data, shared by every tenant: ``sanction_load`` records
each load attempt in sequence, ``sanction_list`` each dated version that validated, and
``sanction_entry`` its designations. They have no tenant column and hold no tenant
data; the worker inserts, the app and the worker read, and nothing is ever changed.
The active list is the latest attempt's list when that attempt succeeded, else none.

Screening is tenant data and restricted: ``screening_run`` is one explicit run against
the active list (or against none, recorded as such), ``screening_result`` each
supplier's result and check states in it, ``screening_hit`` one qualifying entry for
one subject, and ``screening_case`` the durable review item a hit opens. All four carry
the classification column fixed to SCREENING, so only the screening permission sees
them. Only a case's head, status and version change, the version by exactly one.
"""

from alembic import op

from spa.db.rls import classification_column, classification_policy, forced_rls, tenant_policy

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None

SHA = "text NOT NULL CHECK ({0} ~ '^[0-9a-f]{{64}}$')"
REASONS = (
    "('NO_KEY', 'COMPANY_UNVERIFIED', 'COMPANY_AMBIGUOUS', 'CH_UNAVAILABLE', "
    "'CH_RATE_LIMITED', 'CH_INCOMPLETE', 'NO_ACTIVE_LIST', 'LIST_INVALID', 'RELATED_NOT_RUN')"
)
STATES = "('COMPLETE', 'NOT_SCREENED', 'NOT_APPLICABLE')"
SUBJECTS = "('SUPPLIER', 'OFFICER', 'PSC')"
FIXED = "CHECK (restricted_class = 'SCREENING')"


def _check(name: str) -> str:
    # A check's state and reason: a reason exactly when not screened.
    return (
        f"{name}_state text NOT NULL CHECK ({name}_state IN {STATES}),\n"
        f"        {name}_reason text CHECK ({name}_reason IN {REASONS}),\n"
        f"        CHECK (({name}_state = 'NOT_SCREENED') = ({name}_reason IS NOT NULL))"
    )


LIST_TABLES = [
    f"""CREATE TABLE spa.sanction_list (
        id uuid PRIMARY KEY,
        file_sha256 {SHA.format("file_sha256")} UNIQUE,
        generated_on date NOT NULL,
        validation text NOT NULL CHECK (validation IN ('PUBLISHED_SCHEMA', 'FIELDS_ONLY')),
        schema_path text CHECK (char_length(schema_path) BETWEEN 1 AND 1000),
        schema_sha256 text CHECK (schema_sha256 ~ '^[0-9a-f]{{64}}$'),
        entries integer NOT NULL CHECK (entries >= 1),
        names integer NOT NULL CHECK (names >= entries),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (id, file_sha256),
        CHECK ((validation = 'PUBLISHED_SCHEMA')
            = (schema_path IS NOT NULL AND schema_sha256 IS NOT NULL)),
        CHECK (validation = 'PUBLISHED_SCHEMA' OR (schema_path IS NULL AND schema_sha256 IS NULL))
    )""",
    """CREATE TABLE spa.sanction_entry (
        list_id uuid NOT NULL REFERENCES spa.sanction_list (id),
        unique_id text NOT NULL CHECK (char_length(unique_id) BETWEEN 1 AND 64),
        kind text NOT NULL CHECK (kind IN ('INDIVIDUAL', 'ENTITY', 'SHIP')),
        regime text NOT NULL CHECK (char_length(regime) BETWEEN 1 AND 500),
        designated_on date,
        names text[] NOT NULL CHECK (cardinality(names) BETWEEN 1 AND 1000),
        registration_numbers text[] NOT NULL CHECK (cardinality(registration_numbers) <= 200),
        postcodes text[] NOT NULL CHECK (cardinality(postcodes) <= 200),
        birth_months text[] NOT NULL CHECK (cardinality(birth_months) <= 200),
        nationalities text[] NOT NULL CHECK (cardinality(nationalities) <= 200),
        PRIMARY KEY (list_id, unique_id)
    )""",
    f"""CREATE TABLE spa.sanction_load (
        sequence integer PRIMARY KEY CHECK (sequence >= 1),
        previous_sequence integer GENERATED ALWAYS AS (NULLIF(sequence - 1, 0)) STORED
            REFERENCES spa.sanction_load (sequence),
        file_sha256 {SHA.format("file_sha256")},
        outcome text NOT NULL CHECK (outcome IN ('SUCCEEDED', 'FAILED')),
        reason text CHECK (reason IN ('NOT_XML', 'DOCTYPE', 'SCHEMA', 'FIELDS')),
        list_id uuid,
        validation text NOT NULL CHECK (validation IN ('PUBLISHED_SCHEMA', 'FIELDS_ONLY')),
        schema_path text CHECK (char_length(schema_path) BETWEEN 1 AND 1000),
        schema_sha256 text CHECK (schema_sha256 ~ '^[0-9a-f]{{64}}$'),
        generated_on date,
        loaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        UNIQUE (sequence, list_id),
        -- A success cites the version of this very file.
        FOREIGN KEY (list_id, file_sha256) REFERENCES spa.sanction_list (id, file_sha256),
        CHECK ((outcome = 'SUCCEEDED') = (list_id IS NOT NULL)),
        CHECK ((outcome = 'FAILED') = (reason IS NOT NULL)),
        CHECK ((validation = 'PUBLISHED_SCHEMA')
            = (schema_path IS NOT NULL AND schema_sha256 IS NOT NULL)),
        CHECK (validation = 'PUBLISHED_SCHEMA' OR (schema_path IS NULL AND schema_sha256 IS NULL))
    )""",
]

SCREENING_TABLES = [
    f"""CREATE TABLE spa.screening_run (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        load_sequence integer REFERENCES spa.sanction_load (sequence),
        list_id uuid REFERENCES spa.sanction_list (id),
        rule_version text NOT NULL CHECK (rule_version = 'screen-name/2'),
        scope text NOT NULL CHECK (scope IN ('ALL', 'SUPPLIER')),
        suppliers integer NOT NULL CHECK (suppliers >= 0),
        strong integer NOT NULL CHECK (strong >= 0),
        possible integer NOT NULL CHECK (possible >= 0),
        not_screened integer NOT NULL CHECK (not_screened >= 0),
        no_match integer NOT NULL CHECK (no_match >= 0),
        started_at timestamptz NOT NULL,
        finished_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        {classification_column()},
        PRIMARY KEY (tenant_id, id),
        -- The list a run screened against is the one its load attempt activated.
        FOREIGN KEY (load_sequence, list_id) REFERENCES spa.sanction_load (sequence, list_id),
        CHECK (list_id IS NULL OR load_sequence IS NOT NULL),
        CHECK (suppliers = strong + possible + not_screened + no_match),
        {FIXED}
    )""",
    f"""CREATE TABLE spa.screening_result (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        run_id uuid NOT NULL,
        supplier_id uuid NOT NULL,
        result text NOT NULL CHECK (result IN ('STRONG', 'POSSIBLE', 'NOT_SCREENED', 'NO_MATCH')),
        {_check("direct")},
        {_check("identity")},
        {_check("related")},
        hits integer NOT NULL CHECK (hits >= 0),
        {classification_column()},
        PRIMARY KEY (tenant_id, run_id, supplier_id),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.screening_run (tenant_id, id),
        FOREIGN KEY (tenant_id, supplier_id) REFERENCES spa.supplier (tenant_id, id),
        CHECK (direct_state <> 'NOT_APPLICABLE'),
        CHECK ((result IN ('STRONG', 'POSSIBLE')) = (hits > 0)),
        CHECK (result <> 'NO_MATCH' OR (direct_state = 'COMPLETE'
            AND identity_state <> 'NOT_SCREENED' AND related_state <> 'NOT_SCREENED')),
        {FIXED}
    )""",
    f"""CREATE TABLE spa.screening_case (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        case_key {SHA.format("case_key")},
        supplier_id uuid NOT NULL,
        subject_kind text NOT NULL CHECK (subject_kind IN {SUBJECTS}),
        subject_key text NOT NULL CHECK (char_length(subject_key) BETWEEN 1 AND 200),
        unique_id text NOT NULL CHECK (char_length(unique_id) BETWEEN 1 AND 64),
        status text NOT NULL CHECK (status IN ('OPEN', 'CONFIRMED', 'FALSE_POSITIVE')),
        version integer NOT NULL CHECK (version >= 1),
        head_hit_id uuid NOT NULL,
        opened_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        {classification_column()},
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, case_key),
        UNIQUE (tenant_id, id, supplier_id, subject_kind, subject_key, unique_id),
        FOREIGN KEY (tenant_id, supplier_id) REFERENCES spa.supplier (tenant_id, id),
        {FIXED}
    )""",
    f"""CREATE TABLE spa.screening_hit (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        case_id uuid NOT NULL,
        run_id uuid NOT NULL,
        supplier_id uuid NOT NULL,
        subject_kind text NOT NULL CHECK (subject_kind IN {SUBJECTS}),
        subject_key text NOT NULL,
        subject_form text NOT NULL CHECK (char_length(subject_form) BETWEEN 1 AND 500),
        list_id uuid NOT NULL,
        unique_id text NOT NULL,
        matched_form text NOT NULL CHECK (char_length(matched_form) BETWEEN 1 AND 1000),
        score numeric(5, 2) NOT NULL CHECK (score BETWEEN 85 AND 100),
        corroboration text[] NOT NULL CHECK (corroboration
            <@ ARRAY['COMPANY_NUMBER', 'POSTCODE', 'BIRTH_MONTH', 'NATIONALITY']),
        -- What agreed, as compared: [[identifier, value], ...]; the digest covers it.
        agreed jsonb NOT NULL CHECK (jsonb_typeof(agreed) = 'array'
            AND jsonb_array_length(agreed) = cardinality(corroboration)),
        result text NOT NULL CHECK (result IN ('STRONG', 'POSSIBLE')),
        relationship text CHECK (char_length(relationship) BETWEEN 1 AND 200),
        evidence_digest {SHA.format("evidence_digest")},
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        {classification_column()},
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, id, case_id),
        -- One hit per case in a run.
        UNIQUE (tenant_id, case_id, run_id),
        FOREIGN KEY (tenant_id, case_id, supplier_id, subject_kind, subject_key, unique_id)
            REFERENCES spa.screening_case
                (tenant_id, id, supplier_id, subject_kind, subject_key, unique_id),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.screening_run (tenant_id, id),
        FOREIGN KEY (list_id, unique_id) REFERENCES spa.sanction_entry (list_id, unique_id),
        CHECK ((result = 'STRONG') = (cardinality(corroboration) > 0)),
        {FIXED}
    )""",
    # A case's head is one of its own hits, written in the same transaction.
    "ALTER TABLE spa.screening_case ADD CONSTRAINT screening_case_head_fkey "
    "FOREIGN KEY (tenant_id, head_hit_id, id) "
    "REFERENCES spa.screening_hit (tenant_id, id, case_id) DEFERRABLE INITIALLY DEFERRED",
]

GUARDS = [
    """CREATE FUNCTION spa.guard_screening_case() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.version <> OLD.version + 1 THEN
                RAISE EXCEPTION 'screening_case: the version moves by one';
            END IF;
            RETURN NEW;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_screening_case() FROM PUBLIC",
    "CREATE TRIGGER screening_case_guard BEFORE UPDATE ON spa.screening_case "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_screening_case()",
    "CREATE TRIGGER screening_case_no_delete BEFORE DELETE ON spa.screening_case "
    "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
    "CREATE TRIGGER screening_case_no_truncate BEFORE TRUNCATE ON spa.screening_case "
    "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
]

_LISTS = ("sanction_list", "sanction_entry", "sanction_load")
_IMMUTABLE_SCREENING = ("screening_run", "screening_result", "screening_hit")
_SCREENING = (*_IMMUTABLE_SCREENING, "screening_case")

INSERTS = {
    "sanction_list": (
        "id, file_sha256, generated_on, validation, schema_path, schema_sha256, entries, names"
    ),
    "sanction_entry": (
        "list_id, unique_id, kind, regime, designated_on, names, registration_numbers, "
        "postcodes, birth_months, nationalities"
    ),
    "sanction_load": (
        "sequence, file_sha256, outcome, reason, list_id, validation, schema_path, "
        "schema_sha256, generated_on"
    ),
    "screening_run": (
        "tenant_id, id, load_sequence, list_id, rule_version, scope, suppliers, strong, "
        "possible, not_screened, no_match, started_at, restricted_class"
    ),
    "screening_result": (
        "tenant_id, run_id, supplier_id, result, direct_state, direct_reason, identity_state, "
        "identity_reason, related_state, related_reason, hits, restricted_class"
    ),
    "screening_case": (
        "tenant_id, id, case_key, supplier_id, subject_kind, subject_key, unique_id, status, "
        "version, head_hit_id, restricted_class"
    ),
    "screening_hit": (
        "tenant_id, id, case_id, run_id, supplier_id, subject_kind, subject_key, subject_form, "
        "list_id, unique_id, matched_form, score, corroboration, agreed, result, "
        "relationship, evidence_digest, restricted_class"
    ),
}
CASE_UPDATE = "status, version, head_hit_id"

GRANTS = [
    *(f"GRANT SELECT, INSERT ({cols}) ON spa.{t} TO spa_worker" for t, cols in INSERTS.items()),
    f"GRANT UPDATE ({CASE_UPDATE}) ON spa.screening_case TO spa_worker",
    # The list is shared reference data; screening reads reach the app with their routes.
    "GRANT SELECT ON spa.sanction_list, spa.sanction_entry, spa.sanction_load TO spa_app",
]

_KEEP = [
    f"ALTER TABLE spa.{t} ADD CONSTRAINT {t}_downgrade_refused CHECK (false)"
    for t in (*_LISTS, *_SCREENING)
]


def _immutable(name: str) -> list[str]:
    return [
        f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON spa.{name} "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        f"CREATE TRIGGER {name}_no_truncate BEFORE TRUNCATE ON spa.{name} "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the list and screening tables, their guards, policies and grants."""
    security: list[str] = []
    for name in _SCREENING:
        security += [
            *forced_rls(f"spa.{name}"),
            tenant_policy(f"spa.{name}"),
            classification_policy(f"spa.{name}"),
        ]
    immutable = [s for name in (*_LISTS, *_IMMUTABLE_SCREENING) for s in _immutable(name)]
    _execute([*LIST_TABLES, *SCREENING_TABLES, *GUARDS, *immutable, *security, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse if any list or screening row exists."""
    _execute(
        [
            *_KEEP,
            "ALTER TABLE spa.screening_case DROP CONSTRAINT screening_case_head_fkey",
            "DROP TABLE spa.screening_hit",
            "DROP TABLE spa.screening_case",
            "DROP TABLE spa.screening_result",
            "DROP TABLE spa.screening_run",
            "DROP TABLE spa.sanction_load",
            "DROP TABLE spa.sanction_entry",
            "DROP TABLE spa.sanction_list",
            "DROP FUNCTION spa.guard_screening_case()",
        ]
    )
