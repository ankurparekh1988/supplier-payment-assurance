"""Qualify the database before any runtime identity logs in (the hosted window start).

Run with ``python -m spa.db.qualify --logins spa_worker,spa_dispatcher`` as the
administrator (``SPA_PROVISION_DATABASE_*``). It reports every problem it finds, not
just the first:

- the migration preflight's catalog checks (roles, attributes, memberships, ownership,
  effective privileges, default privileges, grant options);
- row-level security enabled and forced on every tenant table;
- the checkpoint role's effective privileges exactly (direct, through PUBLIC or any
  other path): USAGE on the application schemas, SELECT on every relation and nothing
  else, no function EXECUTE;
- nothing in the application schemas granted to PUBLIC: relations, columns, functions
  (their default ACL included) and the schemas themselves;
- exactly the expected roles able to log in at this step;
- no role outside the project holding SET or INHERIT on a project role (a restore's
  temporary membership left behind);
- no Entra mapping (a ``pgaadauth`` label) on the fenced scanner.

It then prints the administrator's own attributes and memberships, for the owner to
approve. Exit status 0 when nothing was found, 1 otherwise.
"""

import argparse
import asyncio
import sys

from sqlalchemy import Connection, text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db import preflight
from spa.db.auth import database_target
from spa.db.roles import ROLE_NAMES, ROLES, SCHEMAS
from spa.settings import ProvisionSettings

CHECKPOINT = "spa_checkpoint"

_UNFORCED = text(
    "SELECT n.nspname || '.' || c.relname FROM pg_class c "
    "JOIN pg_namespace n ON n.oid = c.relnamespace "
    "WHERE n.nspname = ANY(:s) AND c.relkind IN ('r', 'p') "
    "AND EXISTS (SELECT 1 FROM pg_attribute a WHERE a.attrelid = c.oid "
    "AND a.attname = 'tenant_id' AND NOT a.attisdropped) "
    "AND NOT (c.relrowsecurity AND c.relforcerowsecurity) ORDER BY 1"
)
# Effective privileges, however held: direct, through PUBLIC, or on a column.
_CHECKPOINT_RELATIONS = text(
    """
    SELECT n.nspname || '.' || c.relname AS name,
           CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(:r, c.oid, 'SELECT')
                ELSE has_table_privilege(:r, c.oid, 'SELECT') END AS can_select,
           ARRAY(SELECT p FROM unnest(CASE WHEN c.relkind = 'S'
                                           THEN ARRAY['USAGE', 'UPDATE']
                                           ELSE ARRAY['INSERT', 'UPDATE', 'DELETE', 'TRUNCATE',
                                                      'REFERENCES', 'TRIGGER'] END) AS p
                  WHERE CASE WHEN c.relkind = 'S' THEN has_sequence_privilege(:r, c.oid, p)
                             WHEN p IN ('INSERT', 'UPDATE', 'REFERENCES')
                             THEN has_any_column_privilege(:r, c.oid, p)
                             ELSE has_table_privilege(:r, c.oid, p) END
                  ORDER BY 1) AS extra
      FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
     WHERE n.nspname = ANY(:s) AND c.relkind IN ('r', 'p', 'v', 'm', 'S') ORDER BY 1
    """
)
_CHECKPOINT_FUNCTIONS = text(
    "SELECT n.nspname || '.' || p.proname || '(' "
    "|| oidvectortypes(p.proargtypes) || ')' FROM pg_proc p "
    "JOIN pg_namespace n ON n.oid = p.pronamespace "
    "WHERE n.nspname = ANY(:s) AND has_function_privilege(:r, p.oid, 'EXECUTE') ORDER BY 1"
)
# A function with no ACL yet carries the default one, which lets PUBLIC execute it.
_PUBLIC = text(
    """
    SELECT 'PUBLIC: ' || a.privilege_type || ' on ' || x.name FROM (
      SELECT n.nspname || '.' || c.relname AS name, c.relacl AS acl
        FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = ANY(:s)
      UNION ALL
      SELECT n.nspname || '.' || c.relname || '.' || att.attname, att.attacl
        FROM pg_attribute att JOIN pg_class c ON c.oid = att.attrelid
        JOIN pg_namespace n ON n.oid = c.relnamespace
       WHERE n.nspname = ANY(:s) AND att.attacl IS NOT NULL
      UNION ALL
      SELECT n.nspname || '.' || p.proname || '(' || oidvectortypes(p.proargtypes) || ')',
             coalesce(p.proacl, acldefault('f', p.proowner))
        FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
       WHERE n.nspname = ANY(:s)
      UNION ALL
      SELECT 'schema ' || n.nspname, n.nspacl FROM pg_namespace n WHERE n.nspname = ANY(:s)
    ) AS x CROSS JOIN LATERAL aclexplode(x.acl) AS a
    WHERE a.grantee = 0 ORDER BY 1
    """
)
_CHECKPOINT_SCHEMAS = text(
    "SELECT n.nspname, has_schema_privilege(:r, n.oid, 'USAGE') AS usage, "
    "has_schema_privilege(:r, n.oid, 'CREATE') AS can_create "
    "FROM pg_namespace n WHERE n.nspname = ANY(:s) ORDER BY 1"
)
_LOGINS = text("SELECT rolname FROM pg_roles WHERE rolcanlogin AND rolname = ANY(:r)")
_OUTSIDE_MEMBERS = text(
    "SELECT m.rolname || ' in ' || r.rolname FROM pg_auth_members am "
    "JOIN pg_roles r ON r.oid = am.roleid JOIN pg_roles m ON m.oid = am.member "
    "WHERE r.rolname = ANY(:r) AND NOT (m.rolname = ANY(:r)) "
    "AND (am.set_option OR am.inherit_option) ORDER BY 1"
)
_LABELS = text(
    "SELECT count(*) FROM pg_shseclabel l WHERE l.classoid = 'pg_authid'::regclass "
    "AND l.objoid = CAST('spa_scanner' AS regrole)"
)
_ADMIN = text(
    "SELECT r.rolname, r.rolsuper, r.rolcreaterole, r.rolcreatedb, r.rolbypassrls, "
    "r.rolreplication, ARRAY(SELECT g.rolname || CASE WHEN am.set_option THEN ' set' ELSE '' END "
    "|| CASE WHEN am.inherit_option THEN ' inherit' ELSE '' END "
    "|| CASE WHEN am.admin_option THEN ' admin' ELSE '' END "
    "FROM pg_auth_members am JOIN pg_roles g ON g.oid = am.roleid "
    "WHERE am.member = r.oid ORDER BY 1) AS memberships "
    "FROM pg_roles r WHERE r.rolname = current_user"
)


async def qualify(connection: AsyncConnection, logins: frozenset[str]) -> list[str]:
    """Find every problem in the database as it stands.

    Args:
        connection (AsyncConnection): Any role; the administrator in the window.
        logins (frozenset[str]): The project roles that should be able to log in now.

    Returns:
        list[str]: The problems; empty when the database qualifies.
    """
    problems: list[str] = []

    def catalog(sync: Connection) -> None:
        try:
            preflight.check_catalog(sync)
        except preflight.PreflightError as exc:
            problems.append(str(exc))

    await connection.run_sync(catalog)
    params = {"s": list(SCHEMAS), "r": CHECKPOINT}
    for name in (await connection.execute(_UNFORCED, params)).scalars():
        problems.append(f"{name}: row-level security not forced")
    for row in (await connection.execute(_CHECKPOINT_RELATIONS, params)).all():
        if not row.can_select:
            problems.append(f"{CHECKPOINT}: no SELECT on {row.name}")
        for privilege in row.extra:
            problems.append(f"{CHECKPOINT}: {privilege} on {row.name}")
    problems.extend((await connection.execute(_PUBLIC, params)).scalars())
    for function in (await connection.execute(_CHECKPOINT_FUNCTIONS, params)).scalars():
        problems.append(f"{CHECKPOINT}: EXECUTE on {function}")
    for row in (await connection.execute(_CHECKPOINT_SCHEMAS, params)).all():
        if not row.usage or row.can_create:
            problems.append(f"{CHECKPOINT}: schema {row.nspname} must be USAGE only")
    # The migrator is the operator's identity, not a window login.
    login_roles = sorted(role.name for role in ROLES if role.login and role.name != "spa_migrator")
    actual = set((await connection.execute(_LOGINS, {"r": login_roles})).scalars())
    for role in sorted(actual - logins):
        problems.append(f"logins: {role} can log in but shouldn't now")
    for role in sorted((logins & set(login_roles)) - actual):
        problems.append(f"logins: {role} can't log in but should now")
    names = sorted(ROLE_NAMES)
    for member in (await connection.execute(_OUTSIDE_MEMBERS, {"r": names})).scalars():
        problems.append(f"membership {member}: SET or INHERIT held outside the project")
    if await connection.scalar(_LABELS):
        problems.append("spa_scanner has an Entra mapping; it must stay without a credential")
    return problems


async def administrator(connection: AsyncConnection) -> str:
    """Describe the connected administrator, for the owner to approve.

    Args:
        connection (AsyncConnection): The administrator.

    Returns:
        str: Its name, attributes and memberships.
    """
    row = (await connection.execute(_ADMIN)).one()
    flags = [
        name
        for name, held in (
            ("superuser", row.rolsuper),
            ("createrole", row.rolcreaterole),
            ("createdb", row.rolcreatedb),
            ("bypassrls", row.rolbypassrls),
            ("replication", row.rolreplication),
        )
        if held
    ]
    memberships = "; ".join(row.memberships) or "none"
    attributes = ", ".join(flags) or "no attributes"
    return f"administrator {row.rolname}: {attributes}; member of: {memberships}"


async def _run(logins: frozenset[str]) -> int:
    settings = ProvisionSettings()
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        engine = create_async_engine(
            target.url, connect_args=dict(target.connect_args), poolclass=NullPool
        )
        try:
            async with engine.connect() as connection:
                problems = await qualify(connection, logins)
                print(await administrator(connection))
        finally:
            await engine.dispose()
    for problem in problems:
        print(f"problem: {problem}", file=sys.stderr)
    print("qualified" if not problems else f"{len(problems)} problem(s)")
    return 1 if problems else 0


def main(argv: list[str] | None = None) -> int:
    """Qualify the database.

    Args:
        argv (list[str] | None): ``--logins ROLE,ROLE``; defaults to the process's.

    Returns:
        int: 0 when it qualifies, 1 when a problem was found, 2 on bad arguments.
    """
    parser = argparse.ArgumentParser(prog="python -m spa.db.qualify")
    parser.add_argument("--logins", default="", help="roles that should be able to log in now")
    try:
        args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    except SystemExit as exc:
        return 2 if exc.code else 0
    logins = frozenset(r.strip() for r in args.logins.split(",") if r.strip())
    if unknown := sorted(logins - ROLE_NAMES):
        print(f"unknown roles: {', '.join(unknown)}", file=sys.stderr)
        return 2
    return asyncio.run(_run(logins))


if __name__ == "__main__":
    raise SystemExit(main())
