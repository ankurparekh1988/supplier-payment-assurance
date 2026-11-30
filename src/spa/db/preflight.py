"""Checks run before any migration: the right identity, safe roles, owned schemas.

Migrations never create roles. If provisioning hasn't run, or a role has drifted to
something unsafe, the migration stops here with a message saying what to fix.
"""

from sqlalchemy import Connection, text

from spa.db.roles import MEMBERSHIPS, ROLES, SCHEMAS

_HINT = "run `python -m spa.db.provision` as the database administrator"


class PreflightError(RuntimeError):
    """The database isn't ready for migrations, or is configured unsafely."""


def check(connection: Connection) -> None:
    """Verify the migration identity, the roles and the schemas.

    Args:
        connection (Connection): The migration connection.

    Raises:
        PreflightError: Naming the first problem found and how to fix it.
    """
    current, session = connection.execute(text("SELECT current_user, session_user")).one()
    if current != "spa_migrator" or session != "spa_migrator":
        raise PreflightError(f"migrations must log in as spa_migrator, not {session}")

    rows = connection.execute(
        text(
            "SELECT rolname, rolcanlogin, rolsuper OR rolcreaterole OR rolcreatedb "
            "OR rolreplication OR rolbypassrls AS unsafe "
            "FROM pg_catalog.pg_roles WHERE rolname = ANY(:names)"
        ),
        {"names": [role.name for role in ROLES]},
    ).all()
    found = {name: (login, unsafe) for name, login, unsafe in rows}
    for role in ROLES:
        if role.name not in found:
            raise PreflightError(f"role {role.name} is missing; {_HINT}")
        login, unsafe = found[role.name]
        if unsafe or login != role.login:
            raise PreflightError(f"role {role.name} has unsafe attributes; {_HINT}")

    # The migrator may SET ROLE to the owners it hands objects to, without inheriting
    # their privileges, and belongs to nothing else.
    granted = {
        role
        for (role,) in connection.execute(
            text(
                "SELECT r.rolname FROM pg_catalog.pg_auth_members AS am "
                "JOIN pg_catalog.pg_roles AS r ON r.oid = am.roleid "
                "WHERE am.member = 'spa_migrator'::regrole"
            )
        )
    }
    owners = {m.role for m in MEMBERSHIPS if m.member == "spa_migrator"}
    if granted != owners:
        raise PreflightError(f"spa_migrator memberships are {sorted(granted)}; {_HINT}")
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
