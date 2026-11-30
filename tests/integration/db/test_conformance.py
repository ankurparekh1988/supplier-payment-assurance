"""Catalog conformance: the schema matches the registry, and each guard really fires."""

from collections.abc import AsyncIterator

import pytest

from spa.db.rls import classification_column, forced_rls, tenant_policy
from spa.db.roles import MEMBERSHIPS, ROLES
from tests.integration.db import catalog
from tests.integration.db.registry import (
    FUNCTIONS,
    FUTURE,
    SCHEMAS,
    TABLES,
    TENANT_EXPR,
    Function,
    Table,
)
from tests.integration.db.support import Cluster, connect, require_database, rows

require_database()
pytestmark = pytest.mark.integration


async def test_schema_matches_the_registry(cluster: Cluster) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        assert await catalog.check(connection, SCHEMAS) == []


async def test_registry_is_not_vacuous(cluster: Cluster) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        found = await catalog.relations(connection, SCHEMAS)
    tenant_tables = {n for n, t in TABLES.items() if t.kind == "tenant"}
    assert len(tenant_tables) == 7 and tenant_tables <= set(found)
    assert not set(FUTURE) & set(found), "a planned table exists: register it"
    assert not set(FUTURE) & set(TABLES)


async def test_roles_are_unprivileged_with_exact_memberships(cluster: Cluster) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        attributes = await rows(
            connection,
            "SELECT rolname, rolcanlogin, rolsuper, rolcreaterole, rolcreatedb, "
            "rolreplication, rolbypassrls FROM pg_roles WHERE rolname LIKE 'spa\\_%'",
        )
        memberships = await rows(
            connection,
            "SELECT r.rolname, m.rolname, am.admin_option, am.inherit_option, am.set_option "
            "FROM pg_auth_members AS am JOIN pg_roles AS r ON r.oid = am.roleid "
            "JOIN pg_roles AS m ON m.oid = am.member "
            "WHERE r.rolname LIKE 'spa\\_%' OR m.rolname LIKE 'spa\\_%'",
        )
    assert {(r[0], r[1]) for r in attributes} == {(role.name, role.login) for role in ROLES}
    assert not any(any(r[2:]) for r in attributes), "a role has a privileged attribute"
    # No predefined roles (pg_read_all_data and so on), and every membership is
    # SET-only: not inherited, not grantable.
    assert set(memberships) == {(m.role, m.member, False, False, True) for m in MEMBERSHIPS}


async def test_database_schema_and_default_privileges(cluster: Cluster) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        database = await rows(
            connection,
            "SELECT CASE a.grantee WHEN 0 THEN 'PUBLIC' ELSE pg_get_userbyid(a.grantee) END, "
            "a.privilege_type FROM pg_database AS d CROSS JOIN LATERAL aclexplode(d.datacl) AS a "
            "WHERE d.datname = current_database() AND a.grantee <> d.datdba",
        )
        schemas = await rows(
            connection,
            "SELECT n.nspname, CASE a.grantee WHEN 0 THEN 'PUBLIC' "
            "ELSE pg_get_userbyid(a.grantee) END, a.privilege_type FROM pg_namespace AS n "
            "CROSS JOIN LATERAL aclexplode(n.nspacl) AS a "
            "WHERE n.nspname IN ('spa', 'auth', 'public') AND a.grantee <> n.nspowner",
        )
        defaults = await rows(
            connection,
            "SELECT pg_get_userbyid(defaclrole), defaclobjtype::text, defaclacl::text "
            "FROM pg_default_acl",
        )
    logins = {role.name for role in ROLES if role.login}
    # No TEMP for anyone (no temp-schema shadowing) and no CONNECT for PUBLIC.
    assert set(database) == {(role, "CONNECT") for role in logins}
    assert set(schemas) == {
        *{
            ("spa", g, "USAGE")
            for g in ("spa_app", "spa_worker", "spa_dispatcher", "spa_auth_owner")
        },
        *{("auth", g, "USAGE") for g in ("spa_app", "spa_worker")},
    }
    assert ("spa_migrator", "f", "{spa_migrator=X/spa_migrator}") in defaults


async def test_auth_function_is_owned_by_its_nologin_owner(cluster: Cluster) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        found = await catalog.functions(connection, SCHEMAS)
    bootstrap = found["auth.my_memberships()"]
    assert bootstrap["owner"] == "spa_auth_owner" and bootstrap["security_definer"]
    assert not bootstrap["owner_can_login"] and not bootstrap["owner_privileged"]


# --- Each guard must fire on a deliberate mistake (non-vacuity) ---

BAD = "conf_bad"
_GOOD_TENANT = Table(
    "tenant",
    policies=frozenset(
        {
            (
                "tenant_isolation",
                "PERMISSIVE",
                ("spa_app",),
                "ALL",
                TENANT_EXPR,
                TENANT_EXPR,
            )
        }
    ),
    foreign_keys=frozenset({(("tenant_id",), "spa.tenant", ("id",), "a")}),
)


@pytest.fixture
async def bad_schema(cluster: Cluster) -> AsyncIterator[list[str]]:
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql(f"DROP SCHEMA IF EXISTS {BAD} CASCADE")
        await admin.exec_driver_sql(f"CREATE SCHEMA {BAD} AUTHORIZATION spa_migrator")
        await admin.commit()
    tenant_ref = "tenant_id uuid NOT NULL REFERENCES spa.tenant (id)"
    statements = [
        f"CREATE TABLE {BAD}.no_tenant (id uuid PRIMARY KEY)",
        f"CREATE TABLE {BAD}.not_forced (id uuid PRIMARY KEY, {tenant_ref})",
        f"ALTER TABLE {BAD}.not_forced ENABLE ROW LEVEL SECURITY",
        tenant_policy(f"{BAD}.not_forced", ["spa_app"]),
        f"CREATE TABLE {BAD}.or_policy (id uuid PRIMARY KEY, {tenant_ref})",
        *forced_rls(f"{BAD}.or_policy"),
        tenant_policy(f"{BAD}.or_policy", ["spa_app"]),
        f"CREATE POLICY widen ON {BAD}.or_policy FOR SELECT TO PUBLIC USING (true)",
        f"CREATE TABLE {BAD}.public_grant (id uuid PRIMARY KEY, {tenant_ref})",
        *forced_rls(f"{BAD}.public_grant"),
        tenant_policy(f"{BAD}.public_grant", ["spa_app"]),
        f"GRANT SELECT ON {BAD}.public_grant TO PUBLIC",
        f"CREATE TABLE {BAD}.child (id uuid PRIMARY KEY, {tenant_ref}, "
        f"parent_id uuid REFERENCES {BAD}.public_grant (id))",
        *forced_rls(f"{BAD}.child"),
        tenant_policy(f"{BAD}.child", ["spa_app"]),
        f"CREATE TABLE {BAD}.weak_class (id uuid PRIMARY KEY, {tenant_ref}, "
        f"{classification_column()} DEFAULT 'STANDARD')",
        *forced_rls(f"{BAD}.weak_class"),
        tenant_policy(f"{BAD}.weak_class", ["spa_app"]),
        f"CREATE TABLE {BAD}.stray (id uuid PRIMARY KEY)",
        f"CREATE FUNCTION {BAD}.leaky() RETURNS integer LANGUAGE sql SECURITY DEFINER "
        "AS 'SELECT 1'",
        f"GRANT EXECUTE ON FUNCTION {BAD}.leaky() TO PUBLIC",
    ]
    async with connect(cluster, "spa_migrator") as migrator, migrator.begin():
        for statement in statements:
            await migrator.exec_driver_sql(statement)
    async with connect(cluster, "spa_migrator") as migrator:
        problems = await catalog.check(
            migrator,
            [BAD],
            tables={
                f"{BAD}.no_tenant": Table("tenant"),
                f"{BAD}.not_forced": _GOOD_TENANT,
                f"{BAD}.or_policy": _GOOD_TENANT,
                f"{BAD}.public_grant": _GOOD_TENANT,
                f"{BAD}.child": Table(
                    "tenant",
                    policies=_GOOD_TENANT.policies,
                    foreign_keys=_GOOD_TENANT.foreign_keys,
                ),
                f"{BAD}.weak_class": Table(
                    "tenant",
                    policies=_GOOD_TENANT.policies,
                    foreign_keys=_GOOD_TENANT.foreign_keys,
                    classified=True,
                ),
                f"{BAD}.missing": _GOOD_TENANT,
            },
            function_registry={
                f"{BAD}.leaky()": Function(owner="spa_auth_owner", security_definer=True),
                f"{BAD}.absent()": Function(owner="spa_migrator", security_definer=False),
            },
        )
    try:
        yield problems
    finally:
        async with connect(cluster, "admin") as admin:
            await admin.exec_driver_sql(f"DROP SCHEMA {BAD} CASCADE")
            await admin.commit()


@pytest.mark.parametrize(
    "expected",
    [
        f"{BAD}.no_tenant: tenant_id must be uuid NOT NULL with no default",
        f"{BAD}.no_tenant: row-level security must be enabled and forced",
        f"{BAD}.not_forced: row-level security must be enabled and forced",
        f"{BAD}.or_policy: policies differ from the registry",
        f"{BAD}.or_policy: permissive policy widen applies to PUBLIC",
        f"{BAD}.public_grant: granted to PUBLIC",
        f"{BAD}.child: foreign key ('parent_id',) to {BAD}.public_grant omits tenant_id",
        f"{BAD}.weak_class: restricted_class must be text NOT NULL with no default",
        f"{BAD}.weak_class: classified table needs the restrictive screening policy",
        f"{BAD}.stray: unregistered relation",
        f"{BAD}.missing: registered but missing",
        f"{BAD}.leaky(): PUBLIC may execute it",
        f"{BAD}.leaky(): search_path is not pinned as registered",
        f"{BAD}.leaky(): SECURITY DEFINER owner must be NOLOGIN and unprivileged",
        f"{BAD}.leaky(): owner differs from the registry",
        f"{BAD}.absent(): registered but missing",
    ],
)
async def test_each_guard_fires_on_a_deliberate_mistake(
    bad_schema: list[str], expected: str
) -> None:
    assert expected in bad_schema


def test_function_registry_covers_definer_functions() -> None:
    definers = [name for name, spec in FUNCTIONS.items() if spec.security_definer]
    assert definers == ["auth.my_memberships()"]
