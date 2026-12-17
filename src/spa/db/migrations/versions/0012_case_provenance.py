"""Evidence provenance: whether a case's payments are published or synthetic records.

Revision ID: 0012
Revises: 0011

Synthetic months reuse a council's file layout and source key, so the source name alone
read as real council evidence. Each payment's pinned manifest records its licence; these
two functions turn that into a class (PUBLISHED, SYNTHETIC or UNKNOWN per payment) for
the API, which cannot read manifests itself. Owned by the NOLOGIN currency reader, which
already reads manifests for evidence currency, and given only the columns they need.
Missing or unrecognised provenance is UNKNOWN, never PUBLISHED. Descriptive only: no rule,
amount, severity, permission or decision reads it.
"""

# SQL text is built from this module's own constants only.
# ruff: noqa: S608

from alembic import op

from spa.db.rls import CURRENT_TENANT

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None

# The extra columns the reader needs (each table already has, or gets, its tenant policy).
READS = {
    "source_manifest": "licence, licence_evidence_url",
    "case_payment": "tenant_id, case_id, revision_no, payment_id, credit_payment_id",
    "payment": "tenant_id, id, manifest_id",
}
NEW_POLICY = ("case_payment", "payment")

PUBLISHED_LICENCES = ("OGL-UK-3.0",)
"""Open licences the sources' adapters record for published council data."""

_KNOWN = ", ".join(f"'{licence}'" for licence in PUBLISHED_LICENCES)
# A payment's class from its manifest: the synthetic licence, or a recognised open licence
# stated at an https evidence page; anything else (or no manifest row) is unknown. An https
# page alone proves nothing about the licence.
_CLASS = (
    "CASE WHEN m.id IS NULL THEN 'UNKNOWN' "
    "WHEN m.licence = 'synthetic' THEN 'SYNTHETIC' "
    f"WHEN m.licence IN ({_KNOWN}) AND m.licence_evidence_url LIKE 'https://%' "
    "THEN 'PUBLISHED' "
    "ELSE 'UNKNOWN' END"
)
# Many payments' classes as one: all one class, published and synthetic only (MIXED), or
# UNKNOWN when any is unknown or there is nothing to classify.
COMBINE = (
    "CASE WHEN count(*) = 0 OR bool_or(provenance = 'UNKNOWN') THEN 'UNKNOWN' "
    "WHEN bool_and(provenance = 'SYNTHETIC') THEN 'SYNTHETIC' "
    "WHEN bool_and(provenance = 'PUBLISHED') THEN 'PUBLISHED' ELSE 'MIXED' END"
)
_TENANT = (
    f"SELECT {CURRENT_TENANT} AS id "
    "WHERE current_setting('app.auth_mode', true) IN ('member', 'service') "
    f"AND {CURRENT_TENANT} IS NOT NULL"
)

CASE_FUNCTION = f"""CREATE FUNCTION spa.case_provenance(p_case uuid, p_revision integer)
        RETURNS TABLE (payment_id uuid, provenance text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
        WITH t AS ({_TENANT}),
        ids AS (
            SELECT cp.tenant_id, cp.payment_id AS id FROM spa.case_payment cp, t
             WHERE cp.tenant_id = t.id AND cp.case_id = p_case AND cp.revision_no = p_revision
            UNION
            SELECT cp.tenant_id, cp.credit_payment_id FROM spa.case_payment cp, t
             WHERE cp.tenant_id = t.id AND cp.case_id = p_case AND cp.revision_no = p_revision
               AND cp.credit_payment_id IS NOT NULL)
        SELECT ids.id, {_CLASS}
          FROM ids
          LEFT JOIN spa.payment p ON p.tenant_id = ids.tenant_id AND p.id = ids.id
          LEFT JOIN spa.source_manifest m ON m.tenant_id = p.tenant_id AND m.id = p.manifest_id
    $$"""

# The latest build's months, as the summary reports them (a gap month has no manifest and
# so adds nothing; no build at all gives NULL).
EVIDENCE_FUNCTION = f"""CREATE FUNCTION spa.evidence_provenance()
        RETURNS text
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
        WITH t AS ({_TENANT}),
        b AS (SELECT cb.tenant_id, cb.id FROM spa.case_build cb, t
               WHERE cb.tenant_id = t.id ORDER BY cb.generation DESC LIMIT 1),
        classes AS (
            SELECT {_CLASS} AS provenance
              FROM b JOIN spa.case_build_target bt
                ON bt.tenant_id = b.tenant_id AND bt.build_id = b.id
              LEFT JOIN spa.source_manifest m
                ON m.tenant_id = bt.tenant_id AND m.id = bt.manifest_id
             WHERE bt.manifest_id IS NOT NULL)
        SELECT CASE WHEN NOT EXISTS (SELECT 1 FROM b) THEN NULL ELSE {COMBINE} END
          FROM classes
    $$"""

FUNCTIONS = ("spa.case_provenance(uuid, integer)", "spa.evidence_provenance()")


def upgrade() -> None:
    """Grant the reader its columns and policies, and create its two functions."""
    statements = [
        *(f"GRANT SELECT ({cols}) ON spa.{t} TO spa_case_currency" for t, cols in READS.items()),
        *(
            f"CREATE POLICY case_currency_read ON spa.{t} AS PERMISSIVE FOR SELECT "
            f"TO spa_case_currency USING (tenant_id = {CURRENT_TENANT})"
            for t in NEW_POLICY
        ),
        CASE_FUNCTION,
        EVIDENCE_FUNCTION,
        *(f"REVOKE ALL ON FUNCTION {f} FROM PUBLIC" for f in FUNCTIONS),
        *(f"GRANT EXECUTE ON FUNCTION {f} TO spa_app" for f in FUNCTIONS),
        # Hand the functions to their NOLOGIN owner (the 0008 pattern).
        "GRANT CREATE ON SCHEMA spa TO spa_case_currency",
        *(f"ALTER FUNCTION {f} OWNER TO spa_case_currency" for f in FUNCTIONS),
        "REVOKE CREATE ON SCHEMA spa FROM spa_case_currency",
    ]
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def downgrade() -> None:
    """Drop the functions, policies and column grants ``upgrade`` added."""
    statements = [
        # Only the owner can drop its functions; the migrator enters it briefly.
        "SET ROLE spa_case_currency",
        *(f"DROP FUNCTION {f}" for f in FUNCTIONS),
        "RESET ROLE",
        *(f"DROP POLICY case_currency_read ON spa.{t}" for t in NEW_POLICY),
        *(f"REVOKE SELECT ({cols}) ON spa.{t} FROM spa_case_currency" for t, cols in READS.items()),
    ]
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)
