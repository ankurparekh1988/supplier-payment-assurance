"""Read security-relevant catalog state, and check it against the registry.

``check`` returns violations instead of asserting, so the same code runs against the
real schema (expecting none) and against deliberately broken fixtures (expecting each
one to be caught).
"""

from collections import defaultdict
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.db.roles import MEMBERSHIPS, ROLE_NAMES, ROLES
from tests.integration.db.registry import (
    CLASSIFICATION_ROOTS,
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


async def view_options(connection: AsyncConnection, schemas: list[str]) -> dict[str, list[str]]:
    """Every view's storage options (``security_invoker=true`` and so on), by name."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, coalesce(c.reloptions, '{}') FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY(:s) AND c.relkind = 'v'",
        s=schemas,
    )
    return {name: list(options) for name, options in found}


async def view_classes(
    connection: AsyncConnection, schemas: list[str]
) -> dict[str, tuple[bool, set[str]]]:
    """Per view: whether it projects ``restricted_class``, and whose class it reads."""
    projects = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname FROM pg_attribute AS a "
        "JOIN pg_class AS c ON c.oid = a.attrelid JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY(:s) AND c.relkind = 'v' AND a.attname = 'restricted_class' "
        "AND NOT a.attisdropped",
        s=schemas,
    )
    # The view's rewrite rule depends on every column it reads.
    reads = await _fetch(
        connection,
        "SELECT DISTINCT vn.nspname || '.' || v.relname, tn.nspname || '.' || t.relname "
        "FROM pg_rewrite AS r JOIN pg_class AS v ON v.oid = r.ev_class "
        "JOIN pg_namespace AS vn ON vn.oid = v.relnamespace "
        "JOIN pg_depend AS d ON d.classid = 'pg_rewrite'::regclass AND d.objid = r.oid "
        "AND d.refclassid = 'pg_class'::regclass "
        "JOIN pg_class AS t ON t.oid = d.refobjid AND t.oid <> v.oid "
        "JOIN pg_namespace AS tn ON tn.oid = t.relnamespace "
        "JOIN pg_attribute AS ta ON ta.attrelid = t.oid AND ta.attnum = d.refobjsubid "
        "WHERE v.relkind = 'v' AND vn.nspname = ANY(:s) AND ta.attname = 'restricted_class'",
        s=schemas,
    )
    result: dict[str, tuple[bool, set[str]]] = {name: (True, set()) for (name,) in projects}
    for view, source in reads:
        result.setdefault(view, (False, set()))[1].add(source)
    return result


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
        # A dropped column keeps its catalog row (and ACL) under a placeholder name.
        "WHERE n.nspname = ANY(:s) AND a.grantee <> c.relowner AND NOT att.attisdropped",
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


async def relation_owners(connection: AsyncConnection, schemas: list[str]) -> dict[str, str]:
    """The owner of every relation in the schemas."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname, pg_get_userbyid(c.relowner) FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "WHERE n.nspname = ANY(:s) AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S')",
        s=schemas,
    )
    return {name: owner for name, owner in found}


async def grant_options(connection: AsyncConnection, schemas: list[str]) -> list[str]:
    """Every object where someone other than its owner holds WITH GRANT OPTION."""
    found = await _fetch(
        connection,
        "SELECT n.nspname || '.' || c.relname FROM pg_class AS c "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL aclexplode(c.relacl) AS a "
        "WHERE n.nspname = ANY(:s) AND a.is_grantable AND a.grantee <> c.relowner "
        "UNION SELECT n.nspname || '.' || c.relname FROM pg_attribute AS att "
        "JOIN pg_class AS c ON c.oid = att.attrelid "
        "JOIN pg_namespace AS n ON n.oid = c.relnamespace "
        "CROSS JOIN LATERAL aclexplode(att.attacl) AS a "
        "WHERE n.nspname = ANY(:s) AND a.is_grantable AND a.grantee <> c.relowner "
        "UNION SELECT p.oid::regprocedure::text FROM pg_proc AS p "
        "JOIN pg_namespace AS n ON n.oid = p.pronamespace "
        "CROSS JOIN LATERAL aclexplode(p.proacl) AS a "
        "WHERE n.nspname = ANY(:s) AND a.is_grantable AND a.grantee <> p.proowner "
        "UNION SELECT n.nspname FROM pg_namespace AS n "
        "CROSS JOIN LATERAL aclexplode(n.nspacl) AS a "
        "WHERE n.nspname = ANY(:s) AND a.is_grantable AND a.grantee <> n.nspowner "
        "ORDER BY 1",
        s=schemas,
    )
    return [name for (name,) in found]


async def role_problems(connection: AsyncConnection) -> list[str]:
    """Project roles must have safe attributes and exactly the planned memberships."""
    problems: list[str] = []
    attributes = await _fetch(
        connection,
        "SELECT rolname, rolcanlogin, rolbypassrls, rolsuper OR rolcreaterole OR rolcreatedb "
        "OR rolreplication FROM pg_roles WHERE rolname = ANY(:names)",
        names=sorted(ROLE_NAMES),
    )
    found = {name: (login, bypass, unsafe) for name, login, bypass, unsafe in attributes}
    for role in ROLES:
        if role.name not in found:
            problems.append(f"role {role.name}: missing")
        # As provisioned, at rest: only the checkpoint role bypasses RLS, and it is fenced.
        elif found[role.name] != (role.login and not role.fenced_at_rest, role.bypassrls, False):
            problems.append(f"role {role.name}: unsafe attributes")
    memberships = await _fetch(
        connection,
        "SELECT r.rolname, m.rolname, am.admin_option, am.inherit_option, am.set_option, "
        "m.rolsuper OR m.rolcreaterole FROM pg_auth_members AS am "
        "JOIN pg_roles AS r ON r.oid = am.roleid JOIN pg_roles AS m ON m.oid = am.member "
        "WHERE r.rolname = ANY(:names) OR m.rolname = ANY(:names)",
        names=sorted(ROLE_NAMES),
    )
    expected = {(m.role, m.member, False, False, True) for m in MEMBERSHIPS}
    # An administrator's own grants on roles it created (PostgreSQL 16) are its own.
    actual = {
        (granted, member, admin, inherit, set_option)
        for granted, member, admin, inherit, set_option, member_is_admin in memberships
        if member in ROLE_NAMES or not member_is_admin
    }
    for granted, member, *_ in sorted(actual - expected):
        problems.append(f"membership {member} in {granted}: unexpected or unsafe")
    for granted, member, *_ in sorted(expected - actual):
        problems.append(f"membership {member} in {granted}: missing")
    return problems


def _classification_problems(
    name: str,
    spec: Table,
    cols: dict[str, tuple[str, bool, bool]],
    checks: set[str],
    table_policies: set[tuple[Any, ...]],
    fks: set[tuple[tuple[str, ...], str, tuple[str, ...], str]],
    tables: dict[str, Table],
    roots: frozenset[str],
) -> list[str]:
    """A classified table is an approved root, or a dependent tied to its parent's class."""
    if spec.classification is None:
        return [f"{name}: restricted_class on a table not registered as classified"]
    problems: list[str] = []
    if cols.get("restricted_class") != ("text", True, False):
        problems.append(f"{name}: restricted_class must be text NOT NULL with no default")
    closed = "CHECK ((restricted_class = ANY (ARRAY['STANDARD'::text, 'SCREENING'::text])))"
    if closed not in checks:
        problems.append(f"{name}: restricted_class needs the closed CHECK")
    if not any(p[0] == "screening_restricted" and p[1] == "RESTRICTIVE" for p in table_policies):
        problems.append(f"{name}: classified table needs the restrictive screening policy")
    if spec.classification == "root":
        if name not in roots:
            problems.append(f"{name}: not an approved classification root")
        return problems
    parent = spec.class_parent
    if parent is None or parent not in tables or tables[parent].classification is None:
        return [*problems, f"{name}: dependent needs a classified parent in the registry"]
    inherits = False
    for columns, target, target_columns, _ in fks:
        pairs = dict(zip(columns, target_columns, strict=True))
        if (
            target == parent
            and pairs.get("tenant_id") == "tenant_id"
            and pairs.get("restricted_class") == "restricted_class"
        ):
            inherits = True
    if not inherits:
        problems.append(f"{name}: no key carrying tenant_id and restricted_class to {parent}")
    return problems


async def classification_report(
    connection: AsyncConnection,
    schemas: list[str],
    tables: dict[str, Table],
    roots: frozenset[str],
) -> list[str]:
    """Only the classification rules, for schemas without a full registry entry."""
    cols = await columns(connection, schemas)
    checks = await check_constraints(connection, schemas)
    table_policies = await policies(connection, schemas)
    fks = await foreign_keys(connection, schemas)
    problems: list[str] = []
    for name in sorted(cols):
        spec = tables.get(name, Table("system"))
        if "restricted_class" in cols[name] or spec.classification is not None:
            problems += _classification_problems(
                name,
                spec,
                cols[name],
                checks.get(name, set()),
                table_policies.get(name, set()),
                fks.get(name, set()),
                tables,
                roots,
            )
    return problems


async def check(
    connection: AsyncConnection,
    schemas: list[str],
    tables: dict[str, Table] = TABLES,
    function_registry: dict[str, Function] = FUNCTIONS,
    roots: frozenset[str] = CLASSIFICATION_ROOTS,
) -> list[str]:
    """Compare the catalog for ``schemas`` with the registry; return every violation."""
    problems: list[str] = []
    found = await relations(connection, schemas)
    for name in sorted(set(found) - set(tables)):
        problems.append(f"{name}: unregistered relation")
    for name in sorted(set(tables) - set(found)):
        problems.append(f"{name}: registered but missing")

    # A view runs with its owner's rights unless it is security_invoker, which would let
    # it read past the caller's row-level security; every view must be registered as one.
    # The one exception is a registered ``barrier`` view: it runs as its NOLOGIN owner,
    # whose own row-level security applies, and must keep its security barrier.
    options = await view_options(connection, schemas)
    for name in sorted(options):
        kind = tables[name].kind if name in tables else None
        if kind is not None and kind not in ("view", "barrier"):
            problems.append(f"{name}: a view must be registered as a view")
        if kind == "barrier":
            if "security_barrier=true" not in options[name]:
                problems.append(f"{name}: barrier view must be security_barrier")
            if "security_invoker=true" in options[name]:
                problems.append(f"{name}: barrier view must not be security_invoker")
        elif "security_invoker=true" not in options[name]:
            problems.append(f"{name}: view must be security_invoker")
    for name in sorted(set(found) & set(tables)):
        if tables[name].kind in ("view", "barrier") and found[name] != "v":
            problems.append(f"{name}: registered as a view but isn't one")
    # A barrier view's projected class is its protected source's own: a view has no CHECK
    # or class key, so the class must be read from the one registered, classified source.
    for name, (projects, reads) in sorted((await view_classes(connection, schemas)).items()):
        spec = tables.get(name)
        if spec is None or spec.kind != "barrier" or not projects:
            continue
        source = spec.class_source
        if source is None:
            problems.append(
                f"{name}: barrier view projects restricted_class without a class source"
            )
        elif source not in tables or tables[source].classification is None:
            problems.append(f"{name}: class source {source} is not a classified table")
        elif reads != {source}:
            problems.append(f"{name}: projected restricted_class must come from {source}")

    rls = await _rls(connection, schemas)
    actual_policies = await policies(connection, schemas)
    actual_grants = await table_grants(connection, schemas)
    actual_column_grants = await column_grants(connection, schemas)
    actual_fks = await foreign_keys(connection, schemas)
    actual_columns = await columns(connection, schemas)
    checks = await check_constraints(connection, schemas)
    owners = await relation_owners(connection, schemas)
    for name in await grant_options(connection, schemas):
        problems.append(f"{name}: privilege granted WITH GRANT OPTION")
    tenant_tables = {name for name, spec in tables.items() if spec.kind == "tenant"}

    for name in sorted(set(found) & set(tables)):
        spec = tables[name]
        cols = actual_columns.get(name, {})
        if owners.get(name) != spec.owner:
            problems.append(f"{name}: owned by {owners.get(name)}, not {spec.owner}")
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
        if "restricted_class" in cols or spec.classification is not None:
            problems += _classification_problems(
                name,
                spec,
                cols,
                checks.get(name, set()),
                actual_policies.get(name, set()),
                actual_fks.get(name, set()),
                tables,
                roots,
            )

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
