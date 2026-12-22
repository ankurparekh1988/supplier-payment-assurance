"""Checks run before any migration: the right identity, safe roles and privileges.

Migrations never create roles. If provisioning hasn't run, or a role has drifted to
something unsafe, the migration stops here with a message saying what to fix.
"""

from sqlalchemy import Connection, text

from spa.db.agent_sql import VIEWS as AGENT_VIEWS
from spa.db.roles import FUNCTION_OWNERS, MEMBERSHIPS, ROLE_NAMES, ROLES, SCHEMAS

_HINT = "run `python -m spa.db.provision` as the database administrator"


class PreflightError(RuntimeError):
    """The database isn't ready for migrations, or is configured unsafely."""


def check(connection: Connection) -> None:
    """Verify identity, roles, memberships, ownership, effective privileges and grant options.

    Args:
        connection (Connection): The migration connection.

    Raises:
        PreflightError: Naming the first problem found and how to fix it.
    """
    current, session = connection.execute(text("SELECT current_user, session_user")).one()
    if current != "spa_migrator" or session != "spa_migrator":
        raise PreflightError(f"migrations must log in as spa_migrator, not {session}")
    check_catalog(connection)


def check_catalog(connection: Connection) -> None:
    """Verify roles, memberships, ownership, effective privileges and grant options.

    Reads only the catalog, so any role may run it (``spa.db.qualify`` does, as the
    administrator).

    Args:
        connection (Connection): Any connection to the application database.

    Raises:
        PreflightError: Naming the first problem found and how to fix it.
    """
    rows = connection.execute(
        text(
            "SELECT rolname, rolcanlogin, rolbypassrls, rolsuper OR rolcreaterole "
            "OR rolcreatedb OR rolreplication AS unsafe "
            "FROM pg_catalog.pg_roles WHERE rolname = ANY(:names)"
        ),
        {"names": [role.name for role in ROLES]},
    ).all()
    found = {name: (login, bypass, unsafe) for name, login, bypass, unsafe in rows}
    for role in ROLES:
        if role.name not in found:
            raise PreflightError(f"role {role.name} is missing; {_HINT}")
        login, bypass, unsafe = found[role.name]
        # A fenced (NOLOGIN) login role is safe; only the registry's role may bypass RLS. The
        # checkpoint role may also bypass nothing (hosted); the dump itself then refuses it.
        if unsafe or (login and not role.login) or (bypass and not role.bypassrls):
            raise PreflightError(f"role {role.name} has unsafe attributes; {_HINT}")

    _check_memberships(connection)
    owners = {m.role for m in MEMBERSHIPS if m.member == "spa_migrator"}
    for owner in sorted(owners):
        can_set, inherits = connection.execute(
            text(
                "SELECT pg_catalog.pg_has_role('spa_migrator', :r, 'SET'), "
                "pg_catalog.pg_has_role('spa_migrator', :r, 'USAGE')"
            ),
            {"r": owner},
        ).one()
        if not can_set or inherits:
            raise PreflightError(f"spa_migrator must SET ROLE {owner} without INHERIT; {_HINT}")

    schema_owners = {
        name: owner
        for name, owner in connection.execute(
            text(
                "SELECT nspname, pg_catalog.pg_get_userbyid(nspowner) "
                "FROM pg_catalog.pg_namespace WHERE nspname = ANY(:names)"
            ),
            {"names": list(SCHEMAS)},
        )
    }
    for schema in SCHEMAS:
        if schema_owners.get(schema) != "spa_migrator":
            raise PreflightError(f"schema {schema} must exist, owned by spa_migrator; {_HINT}")
    _check_ownership(connection)
    _check_effective_privileges(connection)
    _check_default_privileges(connection)
    _check_no_grant_options(connection)


def _check_effective_privileges(connection: Connection) -> None:
    # Only the migrator may create in the application schemas; no project role may
    # create in public, create schemas or use temporary tables. Effective rights
    # include anything granted to PUBLIC.
    wrong = connection.execute(
        text(
            "SELECT r.rolname || ' has CREATE on schema ' || s.nspname "
            "FROM pg_catalog.pg_roles AS r CROSS JOIN pg_catalog.pg_namespace AS s "
            "WHERE r.rolname = ANY(:roles) AND s.nspname = ANY(:schemas) "
            "AND NOT (r.rolname = 'spa_migrator' AND s.nspname = ANY(:owned)) "
            "AND pg_catalog.has_schema_privilege(r.oid, s.oid, 'CREATE') "
            "UNION ALL "
            "SELECT r.rolname || ' has ' || p.privilege || ' on the database' "
            "FROM pg_catalog.pg_roles AS r "
            "CROSS JOIN (VALUES ('CREATE'), ('TEMP')) AS p(privilege) "
            "WHERE r.rolname = ANY(:roles) "
            "AND pg_catalog.has_database_privilege(r.oid, current_database(), p.privilege) "
            "ORDER BY 1 LIMIT 1"
        ),
        {
            "roles": sorted(ROLE_NAMES),
            "schemas": [*SCHEMAS, "public"],
            "owned": list(SCHEMAS),
        },
    ).scalar()
    if wrong is not None:
        raise PreflightError(f"{wrong}; {_HINT}")


def _check_default_privileges(connection: Connection) -> None:
    # Functions the migrator creates must not default to PUBLIC EXECUTE, and no
    # default privilege of the migrator's may grant anything to PUBLIC.
    revoked, public_default = connection.execute(
        text(
            "SELECT EXISTS (SELECT 1 FROM pg_catalog.pg_default_acl AS d "
            "  WHERE d.defaclrole = 'spa_migrator'::regrole AND d.defaclnamespace = 0 "
            "  AND d.defaclobjtype = 'f' AND NOT EXISTS (SELECT 1 "
            "    FROM pg_catalog.aclexplode(d.defaclacl) AS a "
            "    WHERE a.grantee = 0 AND a.privilege_type = 'EXECUTE')), "
            "EXISTS (SELECT 1 FROM pg_catalog.pg_default_acl AS d "
            "  CROSS JOIN LATERAL pg_catalog.aclexplode(d.defaclacl) AS a "
            "  WHERE d.defaclrole = 'spa_migrator'::regrole AND a.grantee = 0)"
        )
    ).one()
    if not revoked or public_default:
        raise PreflightError(
            "spa_migrator's default privileges must revoke function EXECUTE from PUBLIC "
            f"and grant PUBLIC nothing; {_HINT}"
        )


def _check_memberships(connection: Connection) -> None:
    # Exactly the planned SET-only memberships among project roles. Grants an
    # administrator holds on roles it created (PostgreSQL 16 adds them) are its own.
    rows = connection.execute(
        text(
            "SELECT r.rolname, m.rolname, am.admin_option, am.inherit_option, am.set_option, "
            "m.rolsuper OR m.rolcreaterole "
            "FROM pg_catalog.pg_auth_members AS am "
            "JOIN pg_catalog.pg_roles AS r ON r.oid = am.roleid "
            "JOIN pg_catalog.pg_roles AS m ON m.oid = am.member "
            "WHERE r.rolname = ANY(:names) OR m.rolname = ANY(:names)"
        ),
        {"names": sorted(ROLE_NAMES)},
    )
    expected = {(m.role, m.member) for m in MEMBERSHIPS}
    found = set()
    for role, member, admin, inherit, set_option, member_is_admin in rows:
        if member not in ROLE_NAMES and member_is_admin:
            continue
        if (role, member) not in expected or admin or inherit or not set_option:
            raise PreflightError(f"unexpected or unsafe membership: {member} in {role}; {_HINT}")
        found.add((role, member))
    if missing := expected - found:
        role, member = sorted(missing)[0]
        raise PreflightError(f"membership {member} in {role} is missing; {_HINT}")


def _check_ownership(connection: Connection) -> None:
    # Relations belong to the migrator, except exactly the agent's three views, which must be
    # owner-rights barrier views of the view owner; functions belong to the migrator or to
    # a designated NOLOGIN owner.
    barrier = connection.execute(
        text(
            "SELECT 'spa.' || c.relname FROM pg_catalog.pg_class AS c "
            "WHERE c.relnamespace = 'spa'::regnamespace AND c.relname = ANY(:views) "
            "AND NOT (c.relkind = 'v' AND c.relowner = 'spa_view_owner'::regrole "
            "AND 'security_barrier=true' = ANY(coalesce(c.reloptions, '{}')) "
            "AND NOT 'security_invoker=true' = ANY(coalesce(c.reloptions, '{}'))) "
            "ORDER BY 1 LIMIT 1"
        ),
        {"views": list(AGENT_VIEWS)},
    ).scalar()
    if barrier is not None:
        raise PreflightError(
            f"{barrier} must be a security_barrier view owned by spa_view_owner; {_HINT}"
        )
    wrong = connection.execute(
        text(
            "SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class AS c "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
            "WHERE n.nspname = ANY(:schemas) AND c.relkind IN ('r', 'p', 'v', 'm', 'f', 'S') "
            "AND c.relowner <> 'spa_migrator'::regrole "
            "AND NOT (n.nspname = 'spa' AND c.relname = ANY(:views)) "
            "UNION ALL "
            "SELECT p.oid::regprocedure::text FROM pg_catalog.pg_proc AS p "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace "
            "WHERE n.nspname = ANY(:schemas) AND pg_catalog.pg_get_userbyid(p.proowner) "
            "<> ALL(:owners) ORDER BY 1 LIMIT 1"
        ),
        {
            "schemas": list(SCHEMAS),
            "owners": ["spa_migrator", *FUNCTION_OWNERS],
            "views": list(AGENT_VIEWS),
        },
    ).scalar()
    if wrong is not None:
        raise PreflightError(f"{wrong} has an unexpected owner; {_HINT}")


def _check_no_grant_options(connection: Connection) -> None:
    # Nobody but an owner may pass a privilege on: no WITH GRANT OPTION anywhere.
    granted = connection.execute(
        text(
            "SELECT n.nspname || '.' || c.relname FROM pg_catalog.pg_class AS c "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL pg_catalog.aclexplode(c.relacl) AS a "
            "WHERE n.nspname = ANY(:schemas) AND a.is_grantable AND a.grantee <> c.relowner "
            "UNION ALL "
            "SELECT n.nspname || '.' || c.relname || '.' || att.attname "
            "FROM pg_catalog.pg_attribute AS att "
            "JOIN pg_catalog.pg_class AS c ON c.oid = att.attrelid "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid = c.relnamespace "
            "CROSS JOIN LATERAL pg_catalog.aclexplode(att.attacl) AS a "
            "WHERE n.nspname = ANY(:schemas) AND a.is_grantable AND a.grantee <> c.relowner "
            "UNION ALL "
            "SELECT p.oid::regprocedure::text FROM pg_catalog.pg_proc AS p "
            "JOIN pg_catalog.pg_namespace AS n ON n.oid = p.pronamespace "
            "CROSS JOIN LATERAL pg_catalog.aclexplode(p.proacl) AS a "
            "WHERE n.nspname = ANY(:schemas) AND a.is_grantable AND a.grantee <> p.proowner "
            "UNION ALL "
            "SELECT n.nspname FROM pg_catalog.pg_namespace AS n "
            "CROSS JOIN LATERAL pg_catalog.aclexplode(n.nspacl) AS a "
            "WHERE n.nspname = ANY(:namespaces) AND a.is_grantable AND a.grantee <> n.nspowner "
            "UNION ALL "
            "SELECT 'database ' || d.datname FROM pg_catalog.pg_database AS d "
            "CROSS JOIN LATERAL pg_catalog.aclexplode(d.datacl) AS a "
            "WHERE d.datname = current_database() AND a.is_grantable AND a.grantee <> d.datdba "
            "ORDER BY 1 LIMIT 1"
        ),
        {"schemas": list(SCHEMAS), "namespaces": [*SCHEMAS, "public"]},
    ).scalar()
    if granted is not None:
        raise PreflightError(f"{granted} has a privilege granted WITH GRANT OPTION; {_HINT}")
