"""Supplier identity: Companies House checks and versioned company links (SPA-15).

Revision ID: 0017
Revises: 0016

A ``company_check`` is one recorded Companies House call for one supplier: a search,
with its qualifying candidates and scores, or a profile, with the company's number,
name, status, dates, postcode and previous names. A found profile, and only a found
profile, carries those facts; a failed call keeps its reason and no body digest.

``supplier_company`` holds a supplier's link history, one immutable row per version:
a LINK rests on a found profile of that same supplier and number; an UNLINK follows a
LINK. Versions run 1, 2, 3 with no gap, so two writers racing for the next version
can't both commit. An automatic link (exact current name) is only ever version 1: once
anything has been linked or unlinked, every later link is an operator's.

Both tables are STANDARD company evidence, not screening results: each carries the
classification column fixed to STANDARD, with the restrictive screening policy, like
duplicate evidence. The worker writes them; the app reads them, and the supplier
spellings that lead from a payment to its supplier, for the case-detail member company
status.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

from alembic import op

from spa.db.rls import classification_column, classification_policy, forced_rls, tenant_policy

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None

RULE = "text NOT NULL CHECK ({0} = 'screen-name/1')"
FAILURES = "('NO_KEY', 'CH_UNAVAILABLE', 'CH_RATE_LIMITED', 'CH_INCOMPLETE')"
FOUND_PROFILE = "(kind = 'PROFILE' AND outcome = 'FOUND')"

TABLES = [
    f"""CREATE TABLE spa.company_check (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        supplier_id uuid NOT NULL,
        kind text NOT NULL CHECK (kind IN ('SEARCH', 'PROFILE')),
        outcome text NOT NULL CHECK (outcome IN ('FOUND', 'NOT_FOUND', 'AMBIGUOUS', 'NO_KEY',
            'CH_UNAVAILABLE', 'CH_RATE_LIMITED', 'CH_INCOMPLETE')),
        rule_version {RULE.format("rule_version")},
        query text CHECK (char_length(query) BETWEEN 1 AND 2000),
        company_number text CHECK (company_number ~ '^[A-Z0-9]{{1,10}}$'),
        company_name text CHECK (char_length(company_name) BETWEEN 1 AND 500),
        raw_status text CHECK (char_length(raw_status) BETWEEN 1 AND 64),
        previous_names text[] CHECK (cardinality(previous_names) <= 100),
        incorporated_on date,
        dissolved_on date,
        postcode text CHECK (char_length(postcode) BETWEEN 1 AND 16),
        candidates jsonb NOT NULL CHECK (jsonb_typeof(candidates) = 'array'
            AND jsonb_array_length(candidates) <= 500),
        incomplete boolean NOT NULL,
        response_sha256 text CHECK (response_sha256 ~ '^[0-9a-f]{{64}}$'),
        checked_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        {classification_column()},
        PRIMARY KEY (tenant_id, id),
        -- A link cites a found profile of its own supplier and number through this key.
        UNIQUE (tenant_id, id, supplier_id, company_number),
        FOREIGN KEY (tenant_id, supplier_id) REFERENCES spa.supplier (tenant_id, id),
        CHECK ({FOUND_PROFILE} = (company_number IS NOT NULL AND company_name IS NOT NULL
            AND raw_status IS NOT NULL AND previous_names IS NOT NULL)),
        CHECK ({FOUND_PROFILE} OR (incorporated_on IS NULL AND dissolved_on IS NULL
            AND postcode IS NULL)),
        CHECK (kind = 'SEARCH' OR (jsonb_array_length(candidates) = 0 AND NOT incomplete)),
        CHECK (kind = 'SEARCH' OR outcome <> 'AMBIGUOUS'),
        CHECK (outcome NOT IN {FAILURES} OR response_sha256 IS NULL),
        CHECK (outcome <> 'FOUND' OR response_sha256 IS NOT NULL),
        -- Fixed class: company evidence is STANDARD, never SCREENING.
        CHECK (restricted_class = 'STANDARD')
    )""",
    f"""CREATE TABLE spa.supplier_company (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        supplier_id uuid NOT NULL,
        version integer NOT NULL CHECK (version >= 1),
        previous_version integer GENERATED ALWAYS AS (NULLIF(version - 1, 0)) STORED,
        action text NOT NULL CHECK (action IN ('LINK', 'UNLINK')),
        method text CHECK (method IN ('AUTO_EXACT_CURRENT', 'OPERATOR_CONFIRMED')),
        company_number text,
        profile_check_id uuid,
        rule_version {RULE.format("rule_version")},
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        {classification_column()},
        PRIMARY KEY (tenant_id, supplier_id, version),
        FOREIGN KEY (tenant_id, supplier_id) REFERENCES spa.supplier (tenant_id, id),
        FOREIGN KEY (tenant_id, supplier_id, previous_version)
            REFERENCES spa.supplier_company (tenant_id, supplier_id, version),
        FOREIGN KEY (tenant_id, profile_check_id, supplier_id, company_number)
            REFERENCES spa.company_check (tenant_id, id, supplier_id, company_number),
        CHECK ((action = 'LINK') = (method IS NOT NULL AND company_number IS NOT NULL
            AND profile_check_id IS NOT NULL)),
        CHECK (action = 'LINK' OR (method IS NULL AND company_number IS NULL
            AND profile_check_id IS NULL)),
        CHECK (method IS DISTINCT FROM 'AUTO_EXACT_CURRENT' OR version = 1),
        CHECK (restricted_class = 'STANDARD')
    )""",
]

GUARDS = [
    # A link's composite key already proves a found profile of its supplier and number
    # (only a found profile has a number). An unlink follows a link.
    """CREATE FUNCTION spa.guard_supplier_company() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NEW.action = 'UNLINK' AND NOT EXISTS (
                SELECT 1 FROM spa.supplier_company c
                 WHERE c.tenant_id = NEW.tenant_id AND c.supplier_id = NEW.supplier_id
                   AND c.version = NEW.version - 1 AND c.action = 'LINK') THEN
                RAISE EXCEPTION 'supplier_company: an unlink follows a link';
            END IF;
            RETURN NEW;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_supplier_company() FROM PUBLIC",
    "CREATE TRIGGER supplier_company_guard BEFORE INSERT ON spa.supplier_company "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_supplier_company()",
]

_TABLE_NAMES = ("company_check", "supplier_company")

INSERTS = {
    "company_check": (
        "tenant_id, id, supplier_id, kind, outcome, rule_version, query, company_number, "
        "company_name, raw_status, previous_names, incorporated_on, dissolved_on, postcode, "
        "candidates, incomplete, response_sha256, restricted_class"
    ),
    "supplier_company": (
        "tenant_id, supplier_id, version, action, method, company_number, profile_check_id, "
        "rule_version, restricted_class"
    ),
}
APP_ALIAS = "tenant_id, rule_version, exact_name, name_key"
APP_SUPPLIER = "tenant_id, id, origin_rule_version, origin_key"

GRANTS = [
    *(f"GRANT SELECT, INSERT ({cols}) ON spa.{t} TO spa_worker" for t, cols in INSERTS.items()),
    "GRANT SELECT ON spa.company_check, spa.supplier_company TO spa_app",
    # The path from a member payment's spelling to its supplier, and nothing more.
    f"GRANT SELECT ({APP_ALIAS}) ON spa.supplier_alias TO spa_app",
    f"GRANT SELECT ({APP_SUPPLIER}) ON spa.supplier TO spa_app",
]

_KEEP = [
    f"ALTER TABLE spa.{t} ADD CONSTRAINT {t}_downgrade_refused CHECK (false)" for t in _TABLE_NAMES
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
    """Add the company evidence tables, their guard, policies and grants."""
    security: list[str] = []
    for name in _TABLE_NAMES:
        security += [
            *forced_rls(f"spa.{name}"),
            tenant_policy(f"spa.{name}"),
            classification_policy(f"spa.{name}"),
        ]
    immutable = [s for name in _TABLE_NAMES for s in _immutable(name)]
    _execute([*TABLES, *GUARDS, *immutable, *security, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse if any company evidence exists."""
    _execute(
        [
            *_KEEP,
            f"REVOKE SELECT ({APP_SUPPLIER}) ON spa.supplier FROM spa_app",
            f"REVOKE SELECT ({APP_ALIAS}) ON spa.supplier_alias FROM spa_app",
            "DROP TABLE spa.supplier_company",
            "DROP TABLE spa.company_check",
            "DROP FUNCTION spa.guard_supplier_company()",
        ]
    )
