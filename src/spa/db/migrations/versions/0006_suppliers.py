"""Suppliers: tenant-local name groupings resolved from verified payments (FR-3).

Revision ID: 0006
Revises: 0005

A supplier here is a **provisional name grouping** within one tenant, not a verified
legal entity. Each published spelling of a verified version's named payments gets one
``supplier_alias`` (per rule version), pointing to one ``supplier_key`` (the spelling's
``name-norm/1`` key), which points to one ``supplier``; a spelling or key can instead be
excluded, with a reason, and then belongs to no supplier. A ``supplier_resolution`` row
publishes one version as complete: it can only be inserted when every named payment of
that verified version has an alias, and its counts are recomputed and must match.

Every row is immutable. Payments aren't changed: a payment finds its supplier through
its exact spelling. Nothing here takes a lock on ``source_manifest``: provenance points
at the immutable payment, and the version's eligibility is read without a lock (its
verification is final, and no runtime role can delete a manifest).

These are the schema's rules for the worker's own code, not isolation from a hostile
worker. The key itself is computed in Python; the database proves everything else.
"""

from alembic import op

from spa.db.rls import forced_rls, tenant_policy

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None

RULE = "CHECK ({0} = 'name-norm/1')"
# name-norm/1 is frozen: a completion can only carry its fingerprint. Another rule or
# fingerprint is another rule version, so another migration.
FINGERPRINT = "bdb70b4621066e11574ad03db140f836838d82a4f9309c8b233cc3e222d0d403"
KEY = 'text COLLATE "C"'
COUNT = "integer NOT NULL CHECK ({0} >= 0)"

TABLES = [
    # A key has exactly one index, its primary key, so the per-row key lookups (the alias
    # foreign key, the deferred checks) have only that index to use; tests check they
    # probe the full key under adverse statistics. With extra indexes that also held
    # (tenant_id, rule_version), an empty-looking table led the planner to scan them for
    # every row (R42-C05).
    f"""CREATE TABLE spa.supplier_key (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        rule_version text NOT NULL {RULE.format("rule_version")},
        name_key {KEY} NOT NULL
            CHECK (name_key ~ '^[nx]:' AND octet_length(name_key) BETWEEN 3 AND 1000),
        exclusion text CHECK (exclusion = 'PLACEHOLDER'),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, rule_version, name_key)
    )""",
    # A supplier is the grouping of exactly one key: it names that key, and no other
    # supplier can. A deferred check gives every non-excluded key its supplier.
    f"""CREATE TABLE spa.supplier (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        origin_rule_version text NOT NULL {RULE.format("origin_rule_version")},
        origin_key {KEY} NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, origin_rule_version, origin_key),
        FOREIGN KEY (tenant_id, origin_rule_version, origin_key)
            REFERENCES spa.supplier_key (tenant_id, rule_version, name_key)
    )""",
    f"""CREATE TABLE spa.supplier_alias (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        rule_version text NOT NULL {RULE.format("rule_version")},
        exact_name {KEY} NOT NULL CHECK (char_length(exact_name) BETWEEN 1 AND 500),
        name_key {KEY},
        method text NOT NULL CHECK (method IN ('NEW_KEY', 'JOINED_KEY', 'NO_KEY')),
        mode text NOT NULL CHECK (mode IN ('NORMALIZED', 'EXACT_ONLY', 'NONE')),
        exclusion text CHECK (exclusion IN ('NO_ALNUM', 'KEY_TOO_LONG')),
        first_manifest_id uuid NOT NULL,
        first_record_number integer NOT NULL CHECK (first_record_number BETWEEN 1 AND 100000),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        -- Led by exact_name, and the key index by name_key, so each lookup has exactly one
        -- index whose leading columns it fixes (see supplier_key).
        PRIMARY KEY (exact_name, tenant_id, rule_version),
        FOREIGN KEY (tenant_id, rule_version, name_key)
            REFERENCES spa.supplier_key (tenant_id, rule_version, name_key),
        -- The first payment seen with this spelling: committed, so its version verified.
        FOREIGN KEY (tenant_id, first_manifest_id, first_record_number)
            REFERENCES spa.payment (tenant_id, manifest_id, record_number),
        -- No key, NO_KEY, NONE and an exclusion go together, or not at all.
        CHECK ((name_key IS NULL) = (method = 'NO_KEY')
               AND (method = 'NO_KEY') = (mode = 'NONE')
               AND (mode = 'NONE') = (exclusion IS NOT NULL)),
        -- The key's prefix is its branch.
        CHECK ((mode = 'NORMALIZED') = (name_key IS NOT NULL AND left(name_key, 2) = 'n:')),
        CHECK ((mode = 'EXACT_ONLY') = (name_key IS NOT NULL AND left(name_key, 2) = 'x:'))
    )""",
    # Backs the deferred key-needs-alias check (one probe per new key at commit).
    "CREATE INDEX supplier_alias_key ON spa.supplier_alias (name_key, tenant_id, rule_version) "
    "WHERE name_key IS NOT NULL",
    f"""CREATE TABLE spa.supplier_resolution (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        manifest_id uuid NOT NULL,
        rule_version text NOT NULL {RULE.format("rule_version")},
        rule_fingerprint text NOT NULL CHECK (rule_fingerprint = '{FINGERPRINT}'),
        resolved_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        named_payments {COUNT.format("named_payments")},
        absent_payments {COUNT.format("absent_payments")},
        distinct_spellings {COUNT.format("distinct_spellings")},
        resolved_spellings {COUNT.format("resolved_spellings")},
        excluded_spellings {COUNT.format("excluded_spellings")},
        exact_only_spellings {COUNT.format("exact_only_spellings")},
        resolved_payments {COUNT.format("resolved_payments")},
        excluded_payments {COUNT.format("excluded_payments")},
        PRIMARY KEY (tenant_id, manifest_id, rule_version),
        CHECK (distinct_spellings = resolved_spellings + excluded_spellings),
        CHECK (exact_only_spellings <= resolved_spellings),
        CHECK (named_payments = resolved_payments + excluded_payments),
        CHECK (distinct_spellings <= named_payments)
    )""",
]

# The completion recount, in grouped passes over UNION ALL and no join: one pass over the
# version's named payments with the tenant's aliases, one over those spellings' keys with
# the tenant's keys, with no join for a plan to turn into a per-row rescan. A join here
# became a nested loop rescanning aliases per spelling when statistics said the version
# had one payment (R44-02 class). {t}, {m}, {r}: tenant, version, rule.
COMPLETION_COUNTS = """WITH spellings AS (
                SELECT u.name, sum(u.n) AS n, bool_or(u.alias) AS known,
                       max(u.name_key) AS name_key, max(u.mode) AS mode
                  FROM (SELECT p.supplier_name COLLATE "C" AS name, 1 AS n, false AS alias,
                               NULL::text COLLATE "C" AS name_key, NULL::text AS mode
                          FROM spa.payment p
                         WHERE p.tenant_id = {t} AND p.manifest_id = {m}
                           AND p.supplier_status = 'NAMED'
                        UNION ALL
                        SELECT a.exact_name, 0, true, a.name_key, a.mode
                          FROM spa.supplier_alias a
                         WHERE a.tenant_id = {t} AND a.rule_version = {r}) AS u
                 GROUP BY u.name HAVING sum(u.n) > 0),
            keyed AS (
                SELECT u.name_key, sum(u.n) AS n, sum(u.spellings) AS spellings,
                       sum(u.exact_only) AS exact_only, bool_or(u.excluded) AS excluded
                  FROM (SELECT name_key, n, 1 AS spellings,
                               (mode = 'EXACT_ONLY')::integer AS exact_only, false AS excluded
                          FROM spellings WHERE name_key IS NOT NULL
                        UNION ALL
                        SELECT k.name_key, 0, 0, 0, k.exclusion IS NOT NULL
                          FROM spa.supplier_key k
                         WHERE k.tenant_id = {t} AND k.rule_version = {r}) AS u
                 GROUP BY u.name_key HAVING sum(u.spellings) > 0),
            resolved AS (
                SELECT coalesce(sum(spellings) FILTER (WHERE NOT excluded), 0) AS spellings,
                       coalesce(sum(exact_only) FILTER (WHERE NOT excluded), 0) AS exact_only,
                       coalesce(sum(n) FILTER (WHERE NOT excluded), 0) AS payments
                  FROM keyed)
            SELECT coalesce(bool_and(s.known), true) AS complete,
                   coalesce(sum(s.n), 0) AS named_payments,
                   count(*) AS distinct_spellings,
                   (SELECT spellings FROM resolved) AS resolved_spellings,
                   count(*) - (SELECT spellings FROM resolved) AS excluded_spellings,
                   (SELECT exact_only FROM resolved) AS exact_only,
                   (SELECT payments FROM resolved) AS resolved_payments,
                   coalesce(sum(s.n), 0) - (SELECT payments FROM resolved) AS excluded_payments
              FROM spellings s"""

GUARDS = [
    # Statement-level: every inserted alias's first payment is NAMED, of the same tenant,
    # with exactly this spelling. One indexed lookup per row inserted, nothing more.
    """CREATE FUNCTION spa.guard_supplier_alias() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM added a
                  LEFT JOIN spa.payment p
                    ON p.tenant_id = a.tenant_id AND p.manifest_id = a.first_manifest_id
                   AND p.record_number = a.first_record_number
                 WHERE p.id IS NULL OR p.supplier_status <> 'NAMED'
                    OR p.supplier_name COLLATE "C" <> a.exact_name) THEN
                RAISE EXCEPTION 'supplier_alias provenance doesn''t match its payment';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_supplier_alias() FROM PUBLIC",
    # Deferred, per key: a key commits only with an alias that uses it (no fabricated or
    # orphan key), and, unless excluded, with its supplier. One full-key probe each.
    """CREATE FUNCTION spa.require_key_alias() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (
                SELECT 1 FROM spa.supplier_alias a
                 WHERE a.tenant_id = NEW.tenant_id AND a.rule_version = NEW.rule_version
                   AND a.name_key = NEW.name_key) THEN
                RAISE EXCEPTION 'supplier_key commits only with an alias that uses it';
            END IF;
            IF NEW.exclusion IS NULL AND NOT EXISTS (
                SELECT 1 FROM spa.supplier s
                 WHERE s.tenant_id = NEW.tenant_id AND s.origin_rule_version = NEW.rule_version
                   AND s.origin_key = NEW.name_key) THEN
                RAISE EXCEPTION 'supplier_key commits only with its supplier';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.require_key_alias() FROM PUBLIC",
    # Statement-level: an excluded key never has a supplier.
    """CREATE FUNCTION spa.guard_supplier() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM added s JOIN spa.supplier_key k
                    ON k.tenant_id = s.tenant_id AND k.rule_version = s.origin_rule_version
                   AND k.name_key = s.origin_key
                 WHERE k.exclusion IS NOT NULL) THEN
                RAISE EXCEPTION 'an excluded key has no supplier';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_supplier() FROM PUBLIC",
    # The completion record: the version is verified (read without a lock: final, and no
    # runtime role deletes a manifest), every named payment has an alias, and every
    # count is recomputed here in one grouped pass and must match.
    """CREATE FUNCTION spa.guard_supplier_resolution() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            m record;
            c record;
        BEGIN
            SELECT status, raw_disposition, rows_normalized INTO m FROM spa.source_manifest
             WHERE tenant_id = NEW.tenant_id AND id = NEW.manifest_id;
            IF NOT FOUND OR NOT (m.status = 'VERIFIED'
                    OR (m.status = 'RAW_DELETED' AND m.raw_disposition = 'VERIFIED_DELETED')) THEN
                RAISE EXCEPTION 'supplier_resolution needs a verified version';
            END IF;
            {counts}
              INTO c;
            IF NOT c.complete THEN
                RAISE EXCEPTION 'supplier_resolution: a named payment has no alias';
            END IF;
            IF (NEW.named_payments, NEW.distinct_spellings, NEW.resolved_spellings,
                NEW.excluded_spellings, NEW.exact_only_spellings, NEW.resolved_payments,
                NEW.excluded_payments, NEW.named_payments + NEW.absent_payments)
               IS DISTINCT FROM (c.named_payments::integer, c.distinct_spellings::integer,
                c.resolved_spellings::integer, c.excluded_spellings::integer,
                c.exact_only::integer, c.resolved_payments::integer,
                c.excluded_payments::integer, m.rows_normalized) THEN
                RAISE EXCEPTION 'supplier_resolution counts don''t match the version';
            END IF;
            RETURN NEW;
        END
    $$""".replace(
        "{counts}",
        COMPLETION_COUNTS.format(t="NEW.tenant_id", m="NEW.manifest_id", r="NEW.rule_version"),
    ),
    "REVOKE ALL ON FUNCTION spa.guard_supplier_resolution() FROM PUBLIC",
    "CREATE TRIGGER supplier_alias_provenance AFTER INSERT ON spa.supplier_alias "
    "REFERENCING NEW TABLE AS added FOR EACH STATEMENT "
    "EXECUTE FUNCTION spa.guard_supplier_alias()",
    "CREATE TRIGGER supplier_not_excluded AFTER INSERT ON spa.supplier "
    "REFERENCING NEW TABLE AS added FOR EACH STATEMENT EXECUTE FUNCTION spa.guard_supplier()",
    "CREATE CONSTRAINT TRIGGER supplier_key_has_alias AFTER INSERT ON spa.supplier_key "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION spa.require_key_alias()",
    "CREATE TRIGGER supplier_resolution_complete BEFORE INSERT ON spa.supplier_resolution "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_supplier_resolution()",
]

_TABLE_NAMES = ("supplier", "supplier_key", "supplier_alias", "supplier_resolution")


def _immutable(name: str) -> list[str]:
    # 0005's function: one message, every table.
    return [
        f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON spa.{name} "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        f"CREATE TRIGGER {name}_no_truncate BEFORE TRUNCATE ON spa.{name} "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]


VIEWS = [
    # One row per current payment. A named payment shows a supplier only once its exact
    # version is published complete; until then it's PENDING with no supplier. Read one
    # pinned version at a time (owner contract, R49): a whole tenant in one statement is
    # one alias probe per payment and exceeds the statement limit at volume.
    # Each supplier lookup is a LATERAL subquery with LIMIT 1 (every lookup is unique, so
    # the limit changes no result). The planner can't flatten it into a join, so each is a
    # probe parameterized by the payment's full key. As plain joins, statistics taken
    # with only dead rows left the planner scanning the tenant's rows per payment (R50).
    """CREATE VIEW spa.payment_supplier WITH (security_invoker = true) AS
        SELECT p.tenant_id, p.id AS payment_id, p.manifest_id, p.source, p.period,
               p.record_number, p.supplier_status,
               CASE WHEN p.supplier_status <> 'NAMED' THEN 'NOT_APPLICABLE'
                    WHEN r.manifest_id IS NULL THEN 'PENDING'
                    WHEN a.name_key IS NULL OR k.exclusion IS NOT NULL THEN 'EXCLUDED'
                    ELSE 'RESOLVED' END AS resolution_state,
               CASE WHEN p.supplier_status = 'NAMED' AND r.manifest_id IS NOT NULL
                    THEN coalesce(a.exclusion, k.exclusion) END AS exclusion,
               CASE WHEN p.supplier_status = 'NAMED' AND r.manifest_id IS NOT NULL
                    THEN s.id END AS supplier_id,
               r.rule_version
          FROM spa.current_payment p
          LEFT JOIN spa.supplier_resolution r
            ON r.tenant_id = p.tenant_id AND r.manifest_id = p.manifest_id
           AND r.rule_version = 'name-norm/1'
          LEFT JOIN LATERAL (
                SELECT a.name_key, a.exclusion FROM spa.supplier_alias a
                 WHERE p.supplier_status = 'NAMED' AND r.manifest_id IS NOT NULL
                   AND a.tenant_id = p.tenant_id AND a.rule_version = r.rule_version
                   AND a.exact_name = p.supplier_name COLLATE "C"
                 LIMIT 1) a ON true
          LEFT JOIN LATERAL (
                SELECT k.name_key, k.exclusion FROM spa.supplier_key k
                 WHERE k.tenant_id = p.tenant_id AND k.rule_version = r.rule_version
                   AND k.name_key = a.name_key
                 LIMIT 1) k ON true
          LEFT JOIN LATERAL (
                SELECT s.id FROM spa.supplier s
                 WHERE s.tenant_id = p.tenant_id AND s.origin_rule_version = r.rule_version
                   AND s.origin_key = k.name_key
                 LIMIT 1) s ON true""",
    "COMMENT ON VIEW spa.payment_supplier IS 'Read with an explicit tenant and one pinned "
    "current manifest; take coverage from month_supplier_coverage. Not for unbounded "
    "whole-tenant reads in one statement. Per-version reads do not limit detection to "
    "one month: cross-month comparison combines pinned versions.'",
    # Per month: is the current version's supplier resolution published? SPA-09 reads
    # this to pin coverage; PENDING and UNAVAILABLE months are gaps, never "no match".
    """CREATE VIEW spa.month_supplier_coverage WITH (security_invoker = true) AS
        SELECT v.tenant_id, v.source, v.period, v.manifest_id, v.state AS version_state,
               r.rule_version IS NOT NULL AS resolved, r.rule_version
          FROM spa.month_current_version v
          LEFT JOIN spa.supplier_resolution r
            ON r.tenant_id = v.tenant_id AND r.manifest_id = v.manifest_id
           AND r.rule_version = 'name-norm/1'""",
]

INSERTS = {
    "supplier": "tenant_id, id, origin_rule_version, origin_key",
    "supplier_key": "tenant_id, rule_version, name_key, exclusion",
    "supplier_alias": (
        "tenant_id, rule_version, exact_name, name_key, method, mode, exclusion, "
        "first_manifest_id, first_record_number"
    ),
    "supplier_resolution": (
        "tenant_id, manifest_id, rule_version, rule_fingerprint, named_payments, "
        "absent_payments, distinct_spellings, resolved_spellings, excluded_spellings, "
        "exact_only_spellings, resolved_payments, excluded_payments"
    ),
}

GRANTS = [
    *(f"GRANT SELECT, INSERT ({cols}) ON spa.{t} TO spa_worker" for t, cols in INSERTS.items()),
    "GRANT SELECT ON spa.payment_supplier, spa.month_supplier_coverage TO spa_worker",
]

# Refusals for downgrade: a CHECK that any existing row would violate (validation sees
# every row whatever row-level security hides), so resolved data is never dropped.
_KEEP = [
    f"ALTER TABLE spa.{t} ADD CONSTRAINT {t}_downgrade_refused CHECK (false)" for t in _TABLE_NAMES
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the supplier tables, their guards, the publication views and grants."""
    security: list[str] = []
    for name in _TABLE_NAMES:
        security += [*forced_rls(f"spa.{name}"), tenant_policy(f"spa.{name}")]
    immutable = [s for name in _TABLE_NAMES for s in _immutable(name)]
    _execute([*TABLES, *GUARDS, *immutable, *security, *VIEWS, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse if any supplier row exists."""
    _execute(
        [
            *_KEEP,
            "DROP VIEW spa.month_supplier_coverage",
            "DROP VIEW spa.payment_supplier",
            "DROP TABLE spa.supplier_resolution",
            "DROP TABLE spa.supplier_alias",
            "DROP TABLE spa.supplier",
            "DROP TABLE spa.supplier_key",
            "DROP FUNCTION spa.guard_supplier_resolution()",
            "DROP FUNCTION spa.guard_supplier()",
            "DROP FUNCTION spa.require_key_alias()",
            "DROP FUNCTION spa.guard_supplier_alias()",
        ]
    )
