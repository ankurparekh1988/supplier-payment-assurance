"""SQL for the row-level security template, written once for every migration.

Each function returns statements; migrations execute them. Restrictions beyond tenancy
are RESTRICTIVE policies, so PostgreSQL ANDs them with the tenant policy instead of
ORing them (architecture 5.5). Settings are read with ``missing_ok`` so an unset value
reads as NULL or empty and matches nothing.
"""

from collections.abc import Sequence

TENANT_ROLES = ("spa_migrator", "spa_app", "spa_worker")
"""Roles that reach tenant rows through the ordinary tenant policy."""

CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"
"""The tenant selected for this transaction, or NULL when unset or empty."""

CLASSES = ("STANDARD", "SCREENING")
"""Record classifications. SCREENING rows need the screening permission."""


def forced_rls(table: str) -> list[str]:
    """Turn on row-level security that also binds the table owner.

    Args:
        table (str): Schema-qualified table name.

    Returns:
        list[str]: The statements.
    """
    return [
        f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY",
        f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY",
    ]


def tenant_policy(table: str, roles: Sequence[str] = TENANT_ROLES) -> str:
    """Return the tenant isolation policy: rows of the selected tenant only.

    An unset tenant compares as NULL, so nothing is visible and no write passes
    ``WITH CHECK``.

    Args:
        table (str): Schema-qualified table name.
        roles (Sequence[str]): Roles the policy applies to. Never PUBLIC.

    Returns:
        str: The ``CREATE POLICY`` statement.
    """
    return (
        f"CREATE POLICY tenant_isolation ON {table} AS PERMISSIVE FOR ALL "
        f"TO {', '.join(roles)} "
        f"USING (tenant_id = {CURRENT_TENANT}) WITH CHECK (tenant_id = {CURRENT_TENANT})"
    )


def classification_column() -> str:
    """Return the mandatory classification column definition.

    No default: every insert states its class, normally copied from a trusted parent
    through a composite foreign key.

    Returns:
        str: The column definition, for ``CREATE TABLE``.
    """
    allowed = ", ".join(f"'{name}'" for name in CLASSES)
    return f"restricted_class text NOT NULL CHECK (restricted_class IN ({allowed}))"


def classification_policy(table: str) -> str:
    """Hide SCREENING rows unless the transaction holds the screening permission.

    Args:
        table (str): Schema-qualified table name.

    Returns:
        str: The ``CREATE POLICY`` statement (RESTRICTIVE, every role).
    """
    return (
        f"CREATE POLICY screening_restricted ON {table} AS RESTRICTIVE FOR ALL TO PUBLIC "
        "USING (restricted_class = 'STANDARD' OR (restricted_class = 'SCREENING' "
        "AND current_setting('app.perm_screening', true) = 'on')) "
        "WITH CHECK (restricted_class = 'STANDARD' OR (restricted_class = 'SCREENING' "
        "AND current_setting('app.perm_screening', true) = 'on'))"
    )


def engagement_policy(table: str, record_class: str, period_column: str) -> str:
    """Limit auditors to their engagement's period and record classes.

    Members and service work pass; an auditor passes only with a complete engagement
    whose period covers the row and whose classes include ``record_class``. An unset or
    unknown ``app.auth_mode`` hides every row (architecture 5.5).

    Args:
        table (str): Schema-qualified table name.
        record_class (str): The class name auditors must be granted, e.g. ``payment``.
        period_column (str): The row's business date column.

    Returns:
        str: The ``CREATE POLICY`` statement (RESTRICTIVE, every role).
    """
    return (
        f"CREATE POLICY engagement_scope ON {table} AS RESTRICTIVE FOR ALL TO PUBLIC "
        "USING (current_setting('app.auth_mode', true) IN ('member', 'service') "
        "OR (current_setting('app.auth_mode', true) = 'auditor' "
        "AND NULLIF(current_setting('app.engagement_id', true), '') IS NOT NULL "
        f"AND {period_column} BETWEEN NULLIF(current_setting('app.eng_from', true), '')::date "
        "AND NULLIF(current_setting('app.eng_to', true), '')::date "
        f"AND '{record_class}' = ANY (string_to_array("
        "NULLIF(current_setting('app.eng_classes', true), ''), ','))))"
    )
