"""Create the cluster roles and application schemas, as the database administrator.

Run with ``python -m spa.db.provision``, before migrations, with
``SPA_PROVISION_DATABASE_URL`` (an administrator) and the login-role passwords in
``SPA_PROVISION_<ROLE>_PASSWORD``. It is safe to rerun: missing roles, memberships and
schemas are created, and an existing role with unsafe attributes or an unexpected
membership is reported and left alone, never repaired or dropped.

Hosted (the administrator signs in with Entra): every runtime login is created NOLOGIN
and only the window unfences it, so none can connect before it is fenced. An existing
runtime login that can log in is refused, never switched off behind the window's back.
"""

import asyncio
import re
import sys
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, create_async_engine
from sqlalchemy.pool import NullPool

from spa.db.auth import DatabaseAuthMode, database_target
from spa.db.roles import MEMBERSHIPS, ROLE_NAMES, ROLES, RUNTIME_LOGINS, SCHEMAS
from spa.settings import ProvisionSettings

_UNSAFE_ATTRIBUTES = ("rolsuper", "rolcreaterole", "rolcreatedb", "rolreplication")


class ProvisionError(RuntimeError):
    """The cluster holds a role, membership or schema this project won't accept."""


_OBJECT_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_UNMAPPED = frozenset({"spa_scanner"})
"""Login roles that never get an Entra principal in CP1: no credential means no login."""


async def label_entra_principals(
    connection: AsyncConnection, principals: Mapping[str, str]
) -> None:
    """Map login roles to their Entra identities on Azure Database for PostgreSQL.

    Azure stores the mapping as a ``pgaadauth`` security label on the role; the role keeps
    the attributes provisioning gave it. Everything is validated before any statement
    runs, so a bad entry changes nothing.

    Args:
        connection (AsyncConnection): An administrator connection, inside a transaction.
        principals (Mapping[str, str]): Login role name to the identity's object id.

    Raises:
        ProvisionError: For a role that isn't a mappable login role, or an object id that
            isn't a lower-case UUID.
    """
    logins = {role.name for role in ROLES if role.login}
    for role, object_id in principals.items():
        if role not in logins:
            raise ProvisionError(f"{role} is not a login role")
        if role in _UNMAPPED:
            raise ProvisionError(f"{role} is fenced: it gets no Entra principal")
        if not _OBJECT_ID.fullmatch(object_id):
            raise ProvisionError(f"the object id for {role} must be a lower-case UUID")
    for role, object_id in principals.items():
        # Both values were checked against fixed patterns above, so plain formatting is safe.
        await connection.exec_driver_sql(
            f'SECURITY LABEL FOR "pgaadauth" ON ROLE {role} '
            f"IS 'aadauth,oid={object_id},type=service'"
        )


async def provision(
    connection: AsyncConnection, passwords: Mapping[str, str], *, hosted: bool = False
) -> None:
    """Create or verify every role, membership and schema, in the current database.

    Runs in the caller's transaction, so a failure leaves nothing half-applied.

    Args:
        connection (AsyncConnection): An administrator connection to the target database,
            inside a transaction.
        passwords (Mapping[str, str]): Passwords to set, by login-role name. Roles not
            listed keep their current password.
        hosted (bool): Azure: runtime logins are created NOLOGIN, and one that can log
            in is refused; the checkpoint role is created without BYPASSRLS, which the
            Entra administrator can't grant. Identities sign in with Entra, so no passwords.

    Raises:
        ProvisionError: If an existing role is unsafe, a membership is unexpected, or a
            schema is owned by another role.
        ValueError: If a password is given for an unknown or NOLOGIN role, or at all
            when hosted.
    """
    logins = {role.name for role in ROLES if role.login}
    if unknown := set(passwords) - logins:
        raise ValueError(f"passwords given for non-login roles: {sorted(unknown)}")
    if hosted and passwords:
        raise ValueError("hosted provisioning takes no passwords: identities use Entra")

    await _create_or_verify_roles(connection, hosted=hosted)
    await _verify_or_grant_memberships(connection)
    for role, password in passwords.items():
        await _set_password(connection, role, password)
    await _lock_down_database(connection, logins)
    await _create_or_verify_schemas(connection)
    # Functions the migrator creates are never executable by PUBLIC by default. Changed as
    # the migrator itself: SET alone doesn't let another role change its defaults.
    async with _acting_for(connection, "spa_migrator"):
        await connection.exec_driver_sql("SET LOCAL ROLE spa_migrator")
        await connection.exec_driver_sql(
            "ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC"
        )
        await connection.exec_driver_sql("RESET ROLE")


async def _create_or_verify_roles(connection: AsyncConnection, *, hosted: bool) -> None:
    rows = (
        await connection.execute(
            text(
                "SELECT rolname, rolcanlogin, rolbypassrls, " + ", ".join(_UNSAFE_ATTRIBUTES) + " "
                "FROM pg_catalog.pg_roles WHERE rolname = ANY(:names)"
            ),
            {"names": sorted(ROLE_NAMES)},
        )
    ).mappings()
    existing = {row["rolname"]: row for row in rows}
    for role in ROLES:
        row = existing.get(role.name)
        fenced = role.fenced_at_rest or (hosted and role.name in RUNTIME_LOGINS)
        if row is None:
            login = "LOGIN" if role.login and not fenced else "NOLOGIN"
            # Azure's Entra administrator can't create a BYPASSRLS role, and hosted runs take
            # no checkpoints; the dump itself refuses a role that doesn't bypass RLS.
            bypass = "BYPASSRLS" if role.bypassrls and not hosted else "NOBYPASSRLS"
            await connection.exec_driver_sql(
                f"CREATE ROLE {role.name} {login} NOSUPERUSER NOCREATEDB NOCREATEROLE "
                f"NOREPLICATION {bypass} INHERIT"
            )
            continue
        unsafe = [attribute for attribute in _UNSAFE_ATTRIBUTES if row[attribute]]
        if row["rolbypassrls"] and not role.bypassrls:
            unsafe.append("rolbypassrls")
        # A login role may be fenced; a NOLOGIN role must never log in.
        if row["rolcanlogin"] and not role.login:
            unsafe.append("rolcanlogin")
        if unsafe:
            raise ProvisionError(f"role {role.name} has unsafe attributes: {unsafe}")
        if role.bypassrls and not row["rolbypassrls"] and not hosted:
            raise ProvisionError(f"role {role.name} must bypass row-level security")
        if hosted and role.name in RUNTIME_LOGINS and row["rolcanlogin"]:
            raise ProvisionError(
                f"hosted: {role.name} can log in; only the window unfences a runtime login"
            )


async def _set_password(connection: AsyncConnection, role: str, password: str) -> None:
    # format(%I, %L) quotes on the server. A failure's message would include the
    # statement, so it is replaced by one that names only the role.
    try:
        statement = await connection.scalar(
            text("SELECT format('ALTER ROLE %I PASSWORD %L', CAST(:r AS text), CAST(:p AS text))"),
            {"r": role, "p": password},
        )
        await connection.exec_driver_sql(str(statement))
    except Exception:
        raise ProvisionError(f"could not set the password for {role}") from None


async def _verify_or_grant_memberships(connection: AsyncConnection) -> None:
    expected = {(m.role, m.member) for m in MEMBERSHIPS}
    rows = await connection.execute(
        text(
            "SELECT r.rolname AS role, m.rolname AS member, am.admin_option, "
            "am.inherit_option, am.set_option "
            "FROM pg_catalog.pg_auth_members AS am "
            "JOIN pg_catalog.pg_roles AS r ON r.oid = am.roleid "
            "JOIN pg_catalog.pg_roles AS m ON m.oid = am.member "
            "WHERE (r.rolname = ANY(:names) OR m.rolname = ANY(:names)) "
            # A non-superuser administrator is automatically made an ADMIN member of the
            # roles it creates (PostgreSQL 16); that grant belongs to the administrator.
            "AND m.rolname <> current_user"
        ),
        {"names": sorted(ROLE_NAMES)},
    )
    present = set()
    for role, member, admin, inherit, set_option in rows:
        if (role, member) not in expected:
            raise ProvisionError(f"unexpected membership: {member} in {role}")
        if admin or inherit or not set_option:
            raise ProvisionError(f"membership {member} in {role} has unsafe options")
        present.add((role, member))
    for role, member in sorted(expected - present):
        await connection.exec_driver_sql(
            f"GRANT {role} TO {member} WITH INHERIT FALSE, SET TRUE, ADMIN FALSE"
        )


async def _lock_down_database(connection: AsyncConnection, logins: set[str]) -> None:
    database = await connection.scalar(text("SELECT format('%I', current_database())"))
    # No CONNECT or TEMP for PUBLIC; only the project's login roles may connect.
    await connection.exec_driver_sql(f"REVOKE ALL ON DATABASE {database} FROM PUBLIC")
    await connection.exec_driver_sql(
        f"GRANT CONNECT ON DATABASE {database} TO {', '.join(sorted(logins))}"
    )
    await connection.exec_driver_sql("REVOKE ALL ON SCHEMA public FROM PUBLIC")


async def _create_or_verify_schemas(connection: AsyncConnection) -> None:
    rows = await connection.execute(
        text(
            "SELECT n.nspname, pg_catalog.pg_get_userbyid(n.nspowner) "
            "FROM pg_catalog.pg_namespace AS n WHERE n.nspname = ANY(:names)"
        ),
        {"names": list(SCHEMAS)},
    )
    owners = {name: owner for name, owner in rows}
    for schema, owner in owners.items():
        if owner != "spa_migrator":
            raise ProvisionError(f"schema {schema} is owned by {owner}, not spa_migrator")
    if missing := [schema for schema in SCHEMAS if schema not in owners]:
        async with _acting_for(connection, "spa_migrator"):
            for schema in missing:
                await connection.exec_driver_sql(
                    f"CREATE SCHEMA {schema} AUTHORIZATION spa_migrator"
                )


@asynccontextmanager
async def _acting_for(connection: AsyncConnection, role: str) -> AsyncIterator[None]:
    # Creating an object for another role needs SET on it. A PostgreSQL 16 administrator
    # holds only ADMIN on the roles it created, so it takes SET (never INHERIT) for the
    # statement and gives it back; a role that already has SET is left as it is.
    granted = not await connection.scalar(
        text("SELECT pg_catalog.pg_has_role(current_user, CAST(:r AS text), 'SET')"), {"r": role}
    )
    if granted:
        await connection.exec_driver_sql(
            f"GRANT {role} TO CURRENT_USER WITH SET TRUE, INHERIT FALSE, ADMIN FALSE"
        )
    try:
        yield
    finally:
        if granted:
            await connection.exec_driver_sql(f"REVOKE {role} FROM CURRENT_USER")


async def _run(settings: ProvisionSettings) -> None:
    async with database_target(settings.database_url.get_secret_value(), settings.auth()) as target:
        engine = create_async_engine(
            target.url,
            connect_args=dict(target.connect_args),
            poolclass=NullPool,
            # Errors would otherwise print the bound values, passwords included.
            hide_parameters=True,
        )
        try:
            hosted = settings.auth().mode is not DatabaseAuthMode.PASSWORD
            async with engine.begin() as connection:
                await provision(connection, settings.role_passwords(), hosted=hosted)
                # Same transaction: every runtime login is mapped while it is fenced.
                await label_entra_principals(connection, settings.entra_principal_ids())
        finally:
            await engine.dispose()


def main() -> int:
    """Provision from environment settings.

    Returns:
        int: 0 on success, 1 when the cluster holds something this project won't accept.
    """
    try:
        asyncio.run(_run(ProvisionSettings()))
    except ProvisionError as exc:
        print(f"provisioning refused: {exc}", file=sys.stderr)
        return 1
    print("roles, memberships and schemas are ready")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
