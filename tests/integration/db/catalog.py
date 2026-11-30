"""Read security-relevant catalog state, and check it against the registry.

``check`` returns violations instead of asserting, so the same code runs against the
real schema (expecting none) and against deliberately broken fixtures (expecting each
one to be caught).
"""

from collections import defaultdict
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from tests.integration.db.registry import (
    FUNCTIONS,
    TABLES,
    TENANT_TABLE,
    Function,
    Table,
)

PUBLIC = "PUBLIC"


async def _fetch(connection: AsyncConnection, sql: str, **params: Any) -> list[Any]:
    return list((await connection.execute(text(sql), params)).all())


async def relations(connection: AsyncConnection, schemas: list[str]) -> dict[str, str]:
    """Every table, view, sequence and partition in the schemas, by qualified name."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, c.relkind::text FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY(:s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')",
        s=schemas,
    )
    return {name: kind for name, kind in found}


async def _rls(connection: AsyncConnection, schemas: list[str]) -> dict[str, tuple[bool, bool]]:
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, c.relrowsecurity, c.relforcerowsecurity "
        "FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY(:s) AND c.relkind IN ('r', 'p')",
        s=schemas,
    )
    return {name: (enabled, forced) for name, enabled, forced in found}


async def policies(
    connection: AsyncConnection, schemas: list[str]
) -> dict[str, set[tuple[Any, ...]]]:
    """Policies per table: (name, permissive, roles, command, using, with check)."""
    found = await _fetch(
        connection,
        "SELECT schemaname || '.' || tablename, policyname, permissive, roles, cmd, qual, "
        "with_check FROM pg_policies WHERE schemaname = ANY(:s)",
        s=schemas,
    )
    result: dict[str, set[tuple[Any, ...]]] = defaultdict(set)
    for table, name, permissive, roles, cmd, qual, check in found:
        result[table].add((name, permissive, tuple(sorted(roles)), cmd, qual, check))
    return result


async def table_grants(
    connection: AsyncConnection, schemas: list[str]
) -> dict[str, set[tuple[str, str]]]:
    """Table privileges per table, excluding the owner's own: (grantee, privilege)."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, "
        "CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, "
        "a.privilege_type FROM pg_class AS c JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL aclexplode(c.relacl) AS a "
        "WHERE n.nspname = ANY(:s) AND a.grantee <> c.relowner",
        s=schemas,
    )
    result: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for table, grantee, privilege in found:
        result[table].add((grantee, privilege))
    return result


async def column_grants(
    connection: AsyncConnection, schemas: list[str]
) -> dict[str, set[tuple[str, str, str]]]:
    """Column privileges per table: (column, grantee, privilege)."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, att.attname, "
        "CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, "
        "a.privilege_type FROM pg_attribute AS att "
        "JOIN pg_class AS c ON c.oid = att.attrelid "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL aclexplode(att.attacl) AS a "
        "WHERE n.nspname = ANY(:s) AND a.grantee <> c.relowner",
        s=schemas,
    )
    result: dict[str, set[tuple[str, str, str]]] = defaultdict(set)
    for table, column, grantee, privilege in found:
        result[table].add((column, grantee, privilege))
    return result


async def foreign_keys(
    connection: AsyncConnection, schemas: list[str]
) -> dict[str, set[tuple[tuple[str, ...], str, tuple[str, ...], str]]]:
    """Foreign keys per table: (columns, referenced table, referenced columns, on delete)."""
    found = await _fetch(
        connection,
        "SELECT sn.nspname || '.' || s.relname, "
        "ARRAY(SELECT a.attname FROM unnest(k.conkey) WITH ORDINALITY AS u(n, i) "
        "      JOIN pg_attribute AS a ON a.attrelid = k.conrelid AND a.attnum = u.n "
        "      ORDER BY u.i), "
        "tn.nspname || '.' || t.relname, "
        "ARRAY(SELECT a.attname FROM unnest(k.confkey) WITH ORDINALITY AS u(n, i) "
        "      JOIN pg_attribute AS a ON a.attrelid = k.confrelid AND a.attnum = u.n "
        "      ORDER BY u.i), "
        "k.confdeltype::text "
        "FROM pg_constraint AS k "
        "JOIN pg_class AS s ON s.oid = k.conrelid "
        "JOIN pg_namespace AS sn ON sn.oid = s.relnamespace "
        "JOIN pg_class AS t ON t.oid = k.confrelid "
        "JOIN pg_namespace AS tn ON tn.oid = t.relnamespace "
        "WHERE k.contype = 'f' AND sn.nspname = ANY(:s)",
        s=schemas,
    )
    result: dict[str, set[tuple[tuple[str, ...], str, tuple[str, ...], str]]] = defaultdict(set)
    for table, columns, target, target_columns, on_delete in found:
        result[table].add((tuple(columns), target, tuple(target_columns), on_delete))
    return result


async def columns(
    connection: AsyncConnection, schemas: list[str]
) -> dict[str, dict[str, tuple[str, bool, bool]]]:
    """Columns per table: name -> (type, not null, has default)."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, a.attname, format_type(a.atttypid, a.atttypmod), "
        "a.attnotnull, a.atthasdef FROM pg_attribute AS a "
        "JOIN pg_class AS c ON c.oid = a.attrelid JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY(:s) AND a.attnum > 0 AND NOT a.attisdropped "
        "AND c.relkind IN ('r', 'p')",
        s=schemas,
    )
    result: dict[str, dict[str, tuple[str, bool, bool]]] = defaultdict(dict)
    for table, column, type_, not_null, has_default in found:
        result[table][column] = (type_, not_null, has_default)
    return result


async def check_constraints(connection: AsyncConnection, schemas: list[str]) -> dict[str, set[str]]:
    """CHECK constraint definitions per table."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, pg_get_constraintdef(k.oid) FROM pg_constraint AS k "
        "JOIN pg_class AS c ON c.oid = k.conrelid JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE k.contype = 'c' AND n.nspname = ANY(:s)",
        s=schemas,
    )
    result: dict[str, set[str]] = defaultdict(set)
    for table, definition in found:
        result[table].add(definition)
    return result


async def functions(connection: AsyncConnection, schemas: list[str]) -> dict[str, dict[str, Any]]:
    """Every function and procedure, by signature."""
    found = await _fetch(
        connection,
        "SELECT p.oid::regprocedure::text, pg_get_userbyid(p.proowner), p.prosecdef, "
        "p.proconfig, o.rolcanlogin, o.rolsuper OR o.rolbypassrls, "
        "ARRAY(SELECT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END "
        "      FROM aclexplode(coalesce(p.proacl, acldefault('f', p.proowner))) AS a "
        "      WHERE a.privilege_type = 'EXECUTE' AND a.grantee <> p.proowner ORDER BY 1) "
        "FROM pg_proc AS p JOIN pg_namespace AS n ON n.oid = p.pronamespace "
        "JOIN pg_roles AS o ON o.oid = p.proowner WHERE n.nspname = ANY(:s)",
        s=schemas,
    )
    return {
        signature: {
            "owner": owner,
            "security_definer": definer,
            "config": tuple(config or ()),
            "owner_can_login": can_login,
            "owner_privileged": privileged,
            "execute": tuple(execute),
        }
        for signature, owner, definer, config, can_login, privileged, execute in found
    }


async def check(
    connection: AsyncConnection,
    schemas: list[str],
    tables: dict[str, Table] = TABLES,
    function_registry: dict[str, Function] = FUNCTIONS,
) -> list[str]:
    """Compare the catalog for ``schemas`` with the registry; return every violation."""
    problems: list[str] = []
    found = await relations(connection, schemas)
    for name in sorted(set(found) - set(tables)):
        problems.append(f"{name}: unregistered relation")
    for name in sorted(set(tables) - set(found)):
        problems.append(f"{name}: registered but missing")

    rls = await _rls(connection, schemas)
    actual_policies = await policies(connection, schemas)
    actual_grants = await table_grants(connection, schemas)
    actual_column_grants = await column_grants(connection, schemas)
    actual_fks = await foreign_keys(connection, schemas)
    actual_columns = await columns(connection, schemas)
    checks = await check_constraints(connection, schemas)
    tenant_tables = {name for name, spec in tables.items() if spec.kind == "tenant"}

    for name in sorted(set(found) & set(tables)):
        spec = tables[name]
        cols = actual_columns.get(name, {})
        if spec.kind == "tenant":
            if cols.get("tenant_id") != ("uuid", True, False):
                problems.append(f"{name}: tenant_id must be uuid NOT NULL with no default")
            if rls.get(name) != (True, True):
                problems.append(f"{name}: row-level security must be enabled and forced")
            if (("tenant_id",), TENANT_TABLE, ("id",), "a") not in actual_fks.get(name, set()):
                problems.append(f"{name}: tenant_id must reference {TENANT_TABLE}(id)")
        for fk_columns, target, target_columns, _ in actual_fks.get(name, set()):
            if spec.kind == "tenant" and target in tenant_tables:
                # Composite FKs carry tenant_id onto the target's tenant_id.
                pairs = dict(zip(fk_columns, target_columns, strict=True))
                if pairs.get("tenant_id") != "tenant_id":
                    problems.append(f"{name}: foreign key {fk_columns} to {target} omits tenant_id")
        if actual_fks.get(name, set()) != spec.foreign_keys:
            problems.append(f"{name}: foreign keys differ from the registry")
        if actual_policies.get(name, set()) != spec.policies:
            problems.append(f"{name}: policies differ from the registry")
        for policy in actual_policies.get(name, set()):
            if policy[1] == "PERMISSIVE" and "public" in policy[2]:
                problems.append(f"{name}: permissive policy {policy[0]} applies to PUBLIC")
        grants = actual_grants.get(name, set())
        column_level = actual_column_grants.get(name, set())
        if any(grantee == PUBLIC for grantee, _ in grants) or any(
            grantee == PUBLIC for _, grantee, _ in column_level
        ):
            problems.append(f"{name}: granted to PUBLIC")
        if grants != spec.grants:
            problems.append(f"{name}: table grants differ from the registry")
        if column_level != spec.column_grants:
            problems.append(f"{name}: column grants differ from the registry")
        if "restricted_class" in cols or spec.classified:
            if not spec.classified:
                problems.append(f"{name}: restricted_class on a table not registered as classified")
            if cols.get("restricted_class") != ("text", True, False):
                problems.append(f"{name}: restricted_class must be text NOT NULL with no default")
            closed = "CHECK ((restricted_class = ANY (ARRAY['STANDARD'::text, 'SCREENING'::text])))"
            if closed not in checks.get(name, set()):
                problems.append(f"{name}: restricted_class needs the closed CHECK")
            if not any(
                p[0] == "screening_restricted" and p[1] == "RESTRICTIVE"
                for p in actual_policies.get(name, set())
            ):
                problems.append(f"{name}: classified table needs the restrictive screening policy")

    actual_functions = await functions(connection, schemas)
    for signature in sorted(set(actual_functions) - set(function_registry)):
        problems.append(f"{signature}: unregistered function")
    for signature in sorted(set(function_registry) - set(actual_functions)):
        problems.append(f"{signature}: registered but missing")
    for signature in sorted(set(actual_functions) & set(function_registry)):
        actual, expected = actual_functions[signature], function_registry[signature]
        if "PUBLIC" in actual["execute"]:
            problems.append(f"{signature}: PUBLIC may execute it")
        if actual["execute"] != tuple(sorted(expected.execute)):
            problems.append(f"{signature}: EXECUTE grants differ from the registry")
        if actual["owner"] != expected.owner:
            problems.append(f"{signature}: owner differs from the registry")
        if actual["config"] != (f"search_path={expected.search_path}",):
            problems.append(f"{signature}: search_path is not pinned as registered")
        if actual["security_definer"] != expected.security_definer:
            problems.append(f"{signature}: SECURITY DEFINER differs from the registry")
        if actual["security_definer"] and (actual["owner_can_login"] or actual["owner_privileged"]):
            problems.append(f"{signature}: SECURITY DEFINER owner must be NOLOGIN and unprivileged")
    return problems
