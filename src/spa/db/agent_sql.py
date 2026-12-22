"""SQL for the agent's reads, shared by migration 0014 and the class-inheritance fixture.

The views are security barriers owned by ``spa_view_owner``, so row-level security on
their sources applies to that owner. They read only the pinned case revision's
insert-only rows and immutable payments, and nothing at all unless the transaction sets
the tenant, member or service mode, the case and the revision. No view reads the mutable
``review_case`` header: the status is checked by the worker's head statement instead.
"""

# SQL here is assembled from module constants and the caller's schema name only.
# ruff: noqa: S608

from spa.db.cases import CURRENT_RULE
from spa.db.rls import CURRENT_TENANT

AGENT_CASE = "NULLIF(current_setting('app.agent_case', true), '')::uuid"
"""The case the agent transaction is pinned to, or NULL when unset."""
AGENT_REVISION = "NULLIF(current_setting('app.agent_revision', true), '')::integer"
"""The pinned revision, or NULL when unset."""

# Migration 0012's rules, kept textually equal by a test: one payment's class from its
# manifest (alias ``m``), and many classes as one.
PAYMENT_CLASS = (
    "CASE WHEN m.id IS NULL THEN 'UNKNOWN' "
    "WHEN m.licence = 'synthetic' THEN 'SYNTHETIC' "
    "WHEN m.licence IN ('OGL-UK-3.0') AND m.licence_evidence_url LIKE 'https://%' "
    "THEN 'PUBLISHED' "
    "ELSE 'UNKNOWN' END"
)
PROVENANCE_COMBINE = (
    "CASE WHEN count(*) = 0 OR bool_or(provenance = 'UNKNOWN') THEN 'UNKNOWN' "
    "WHEN bool_and(provenance = 'SYNTHETIC') THEN 'SYNTHETIC' "
    "WHEN bool_and(provenance = 'PUBLISHED') THEN 'PUBLISHED' ELSE 'MIXED' END"
)

OWNER_READS = {
    "case_revision": (
        "tenant_id, case_id, revision_no, family, severity, amount, n, m, exposure, reasons, "
        "restricted_class"
    ),
    "case_payment": (
        "tenant_id, case_id, revision_no, payment_id, role, gross, reversal_status, "
        "reversal_source, credit_payment_id, restricted_class"
    ),
    "case_flag": (
        "tenant_id, case_id, revision_no, pair_key, rule, disposition, earlier_payment_id, "
        "later_payment_id, reversal_status, credit_payment_id, severity, restricted_class"
    ),
    "payment": (
        "tenant_id, id, manifest_id, payment_date, period, record_number, source, supplier_name"
    ),
    "source_manifest": "tenant_id, id, licence, licence_evidence_url",
}
"""The only columns the view owner may read, per source table."""

VIEWS = ("agent_case", "agent_member", "agent_flag")


def _class_of(schema: str, payment: str) -> str:
    """One payment's class, UNKNOWN when the payment or its manifest is missing."""
    return (
        f"(SELECT {PAYMENT_CLASS} FROM (SELECT 1) one "
        f"LEFT JOIN {schema}.payment p ON p.tenant_id = {CURRENT_TENANT} AND p.id = {payment} "
        f"LEFT JOIN {schema}.source_manifest m ON m.tenant_id = p.tenant_id "
        "AND m.id = p.manifest_id)"
    )


def owner_policies(schema: str = "spa") -> list[str]:
    """SELECT-only tenant policies for the view owner on each source table.

    Args:
        schema (str): The schema holding the sources.

    Returns:
        list[str]: One ``CREATE POLICY`` per source.
    """
    return [
        f"CREATE POLICY agent_view_read ON {schema}.{table} AS PERMISSIVE FOR SELECT "
        f"TO spa_view_owner USING (tenant_id = {CURRENT_TENANT})"
        for table in OWNER_READS
    ]


def views(schema: str = "spa") -> list[str]:
    """The three agent views over ``schema``'s sources, in ``schema``.

    Args:
        schema (str): The schema holding the sources and the views.

    Returns:
        list[str]: One ``CREATE VIEW`` per view.
    """
    pinned = f"case_id = {AGENT_CASE} AND revision_no = {AGENT_REVISION}"
    payments = (
        f"SELECT payment_id AS id FROM {schema}.case_payment WHERE {pinned} "
        f"UNION SELECT credit_payment_id FROM {schema}.case_payment WHERE {pinned} "
        "AND credit_payment_id IS NOT NULL"
    )
    return [
        f"""CREATE VIEW {schema}.agent_case WITH (security_barrier = true) AS
            SELECT v.tenant_id, v.case_id, v.family, v.revision_no, v.severity, v.amount,
                   v.n, v.m, v.exposure, v.reasons, v.restricted_class,
                   (SELECT {PROVENANCE_COMBINE}
                      FROM (SELECT {_class_of(schema, "ids.id")} AS provenance
                              FROM ({payments}) ids) classes) AS provenance
              FROM {schema}.case_revision v
             WHERE v.case_id = {AGENT_CASE} AND v.revision_no = {AGENT_REVISION}""",
        f"""CREATE VIEW {schema}.agent_member WITH (security_barrier = true) AS
            SELECT cp.tenant_id, cp.case_id, cp.revision_no, cp.payment_id, cp.role, cp.gross,
                   cp.reversal_status, cp.reversal_source, cp.credit_payment_id,
                   p.payment_date, p.period, p.record_number, p.source, p.manifest_id,
                   p.supplier_name, {_class_of(schema, "cp.payment_id")} AS provenance,
                   CASE WHEN cp.credit_payment_id IS NOT NULL
                        THEN {_class_of(schema, "cp.credit_payment_id")} END
                       AS credit_provenance,
                   cp.restricted_class
              FROM {schema}.case_payment cp
              LEFT JOIN {schema}.payment p ON p.tenant_id = cp.tenant_id
                   AND p.id = cp.payment_id
             WHERE cp.case_id = {AGENT_CASE} AND cp.revision_no = {AGENT_REVISION}""",
        f"""CREATE VIEW {schema}.agent_flag WITH (security_barrier = true) AS
            SELECT f.tenant_id, f.case_id, f.revision_no, f.pair_key, f.rule, f.disposition,
                   f.earlier_payment_id, f.later_payment_id, f.reversal_status,
                   f.credit_payment_id, f.severity, f.restricted_class
              FROM {schema}.case_flag f
             WHERE f.case_id = {AGENT_CASE} AND f.revision_no = {AGENT_REVISION}""",
    ]


HEAD = (
    "WITH e AS (SELECT generation, build_id FROM spa.case_evidence_state()) "
    "SELECT c.status, c.revision_no, c.restricted_class, (SELECT build_id FROM e) AS build_id, "
    f"(SELECT generation FROM e) AS build_generation, {CURRENT_RULE} AS current "
    "FROM spa.review_case c WHERE c.tenant_id = :tenant AND c.id = :case_id"
)
"""The worker's one head statement: the case header and its current build, as the API
judges currency (``cases.CURRENT_RULE``)."""

# The API's member order (cases._MEMBER_KEY): the original first, then copies by date,
# source and record; the payment ID makes it unique.
_MEMBER_KEY = (
    "(CASE role WHEN 'ORIGINAL' THEN '0' ELSE '1' END) || to_char(payment_date, 'YYYYMMDD') "
    "|| rpad(source, 32) || lpad(record_number::text, 6, '0') || payment_id::text"
)
_MEMBER = (
    "SELECT tenant_id, case_id, revision_no, payment_id, role, gross, reversal_status, "
    "reversal_source, credit_payment_id, payment_date, period, record_number, source, "
    "manifest_id, supplier_name, provenance, credit_provenance, restricted_class "
    "FROM spa.agent_member"
)
TEMPLATES = {
    "get_case": (
        "SELECT tenant_id, case_id, family, revision_no, severity, amount, n, exposure, "
        "reasons, restricted_class, provenance FROM spa.agent_case"
    ),
    "list_case_flags": (
        "SELECT tenant_id, case_id, revision_no, pair_key, rule, disposition, "
        "earlier_payment_id, later_payment_id, reversal_status, credit_payment_id, severity, "
        'restricted_class FROM spa.agent_flag ORDER BY pair_key COLLATE "C"'
    ),
    "case_members": f'{_MEMBER} ORDER BY ({_MEMBER_KEY}) COLLATE "C"',
    "member_detail": f"{_MEMBER} WHERE payment_id = :payment_id",
}
"""The agent's fixed statements, by the name the guard passes; none takes a tenant or case."""
