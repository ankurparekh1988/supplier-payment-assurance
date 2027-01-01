"""Catalog conformance: the schema matches the registry, and each guard really fires."""

from collections.abc import AsyncIterator
from typing import Literal

import pytest

from spa.db.rls import (
    classification_column,
    classification_policy,
    forced_rls,
    tenant_policy,
)
from spa.db.roles import MEMBERSHIPS, ROLES
from tests.integration.db import catalog
from tests.integration.db.registry import (
    FUNCTIONS,
    FUTURE,
    FUTURE_FUNCTIONS,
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
    assert len(tenant_tables) == 54 and tenant_tables <= set(found)
    views = {n for n, t in TABLES.items() if t.kind == "view"}
    assert len(views) == 8 and views <= set(found)
    assert not set(FUTURE) & set(found), "a planned table exists: register it"
    assert not set(FUTURE) & set(TABLES)


async def test_planned_scanner_functions_are_documented_not_created(cluster: Cluster) -> None:
    # E1.4: exactly four, created with their behaviour in SPA-28 and never as stubs.
    assert len(FUTURE_FUNCTIONS) == 4
    assert {name.split("(")[0] for name in FUTURE_FUNCTIONS} == {
        "scan.acquire",
        "scan.renew",
        "scan.complete",
        "scan.fail",
    }
    async with connect(cluster, "spa_migrator") as connection:
        schemas = await rows(connection, "SELECT 1 FROM pg_namespace WHERE nspname = 'scan'")
    assert schemas == []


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
    assert {(r[0], r[1]) for r in attributes} == {
        (role.name, role.login and not role.fenced_at_rest) for role in ROLES
    }
    assert not any(any(r[2:6]) for r in attributes), "a role has a privileged attribute"
    # The one exception: the checkpoint role reads every tenant for the full backup.
    assert {r[0] for r in attributes if r[6]} == {"spa_checkpoint"}
    # No predefined roles (pg_read_all_data and so on), and every membership is
    # SET-only: not inherited, not grantable.
    assert set(memberships) == {(m.role, m.member, False, False, True) for m in MEMBERSHIPS}


async def test_role_check_reports_nothing_today(cluster: Cluster) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        assert await catalog.role_problems(connection) == []


@pytest.mark.parametrize(
    ("change", "revert", "expected"),
    [
        (
            "GRANT spa_dispatcher TO spa_app",
            "REVOKE spa_dispatcher FROM spa_app",
            "membership spa_app in spa_dispatcher: unexpected or unsafe",
        ),
        (
            "GRANT spa_agent_ro TO spa_worker WITH INHERIT TRUE",
            "GRANT spa_agent_ro TO spa_worker WITH INHERIT FALSE",
            "membership spa_worker in spa_agent_ro: unexpected or unsafe",
        ),
        (
            "ALTER ROLE spa_view_owner CREATEDB",
            "ALTER ROLE spa_view_owner NOCREATEDB",
            "role spa_view_owner: unsafe attributes",
        ),
    ],
)
async def test_role_check_fires_on_drift(
    cluster: Cluster, change: str, revert: str, expected: str
) -> None:
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql(change)
        await admin.commit()
        try:
            async with connect(cluster, "spa_migrator") as connection:
                assert expected in await catalog.role_problems(connection)
        finally:
            await admin.exec_driver_sql(revert)
            await admin.commit()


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
            for g in (
                "spa_app",
                "spa_worker",
                "spa_dispatcher",
                "spa_auth_owner",
                "spa_case_currency",
                "spa_window_owner",
                "spa_checkpoint",
                "spa_view_owner",
                "spa_agent_ro",
            )
        },
        *{("auth", g, "USAGE") for g in ("spa_app", "spa_worker", "spa_checkpoint")},
    }
    assert ("spa_migrator", "f", "{spa_migrator=X/spa_migrator}") in defaults


async def test_auth_function_is_owned_by_its_nologin_owner(cluster: Cluster) -> None:
    async with connect(cluster, "spa_migrator") as connection:
        found = await catalog.functions(connection, SCHEMAS)
    for name in ("auth.my_memberships()", "auth.lock_my_membership()"):
        function = found[name]
        assert function["owner"] == "spa_auth_owner" and function["security_definer"]
        assert not function["owner_can_login"] and not function["owner_privileged"]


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


_SCREENING_POLICY = (
    "screening_restricted",
    "RESTRICTIVE",
    ("public",),
    "ALL",
    "((restricted_class = 'STANDARD'::text) OR ((restricted_class = 'SCREENING'::text) AND "
    "(current_setting('app.perm_screening'::text, true) = 'on'::text)))",
    "((restricted_class = 'STANDARD'::text) OR ((restricted_class = 'SCREENING'::text) AND "
    "(current_setting('app.perm_screening'::text, true) = 'on'::text)))",
)


def _classified(table: str, columns: str) -> list[str]:
    return [
        f"CREATE TABLE {table} (id uuid PRIMARY KEY, {columns}, {classification_column()}, "
        "UNIQUE (tenant_id, id))",
        *forced_rls(table),
        tenant_policy(table, ["spa_app"]),
        classification_policy(table),
    ]


def _classified_spec(
    classification: Literal["root", "dependent"], parent: str | None = None
) -> Table:
    return Table(
        "tenant",
        policies=_GOOD_TENANT.policies | {_SCREENING_POLICY},
        foreign_keys=_GOOD_TENANT.foreign_keys,
        classification=classification,
        class_parent=parent,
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
        f"GRANT SELECT ON {BAD}.public_grant TO spa_worker WITH GRANT OPTION",
        f"CREATE TABLE {BAD}.owned_elsewhere (id uuid PRIMARY KEY, {tenant_ref})",
        *forced_rls(f"{BAD}.owned_elsewhere"),
        tenant_policy(f"{BAD}.owned_elsewhere", ["spa_app"]),
        # Classification: an approved root, a root nobody approved, and a dependent whose
        # key to its parent leaves the class out.
        *_classified(f"{BAD}.approved_root", tenant_ref),
        *_classified(f"{BAD}.self_classed", tenant_ref),
        *_classified(
            f"{BAD}.loose_child",
            f"{tenant_ref}, root_id uuid NOT NULL, FOREIGN KEY (tenant_id, root_id) "
            f"REFERENCES {BAD}.approved_root (tenant_id, id)",
        ),
        f"CREATE FUNCTION {BAD}.leaky() RETURNS integer LANGUAGE sql SECURITY DEFINER "
        "AS 'SELECT 1'",
        f"GRANT EXECUTE ON FUNCTION {BAD}.leaky() TO PUBLIC",
        # Views: one that runs as its owner, one with an unregistered reader, one unregistered.
        f"CREATE VIEW {BAD}.definer_view AS SELECT id FROM {BAD}.no_tenant",
        f"CREATE VIEW {BAD}.wide_view WITH (security_invoker = true) AS "
        f"SELECT id FROM {BAD}.no_tenant",
        f"GRANT SELECT ON {BAD}.wide_view TO spa_app",
        f"CREATE VIEW {BAD}.stray_view WITH (security_invoker = true) AS "
        f"SELECT id FROM {BAD}.no_tenant",
        f"CREATE VIEW {BAD}.not_a_view_spec WITH (security_invoker = true) AS "
        f"SELECT id FROM {BAD}.no_tenant",
        # Owner-rights views: one without the barrier, one that is an invoker view.
        f"CREATE VIEW {BAD}.no_barrier AS SELECT id FROM {BAD}.no_tenant",
        f"CREATE VIEW {BAD}.invoker_barrier WITH (security_barrier = true, "
        f"security_invoker = true) AS SELECT id FROM {BAD}.no_tenant",
        # Owner-rights views projecting a class: a constant, and one with no registered source.
        f"CREATE VIEW {BAD}.constant_class WITH (security_barrier = true) AS "
        f"SELECT id, 'STANDARD'::text AS restricted_class FROM {BAD}.approved_root",
        f"CREATE VIEW {BAD}.unsourced_class WITH (security_barrier = true) AS "
        f"SELECT id, restricted_class FROM {BAD}.approved_root",
    ]
    async with connect(cluster, "spa_migrator") as migrator, migrator.begin():
        for statement in statements:
            await migrator.exec_driver_sql(statement)
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql(f"ALTER TABLE {BAD}.owned_elsewhere OWNER TO spa_app")
        await admin.commit()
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
                    classification="dependent",
                ),
                f"{BAD}.owned_elsewhere": _GOOD_TENANT,
                f"{BAD}.approved_root": _classified_spec("root"),
                f"{BAD}.self_classed": _classified_spec("root"),
                f"{BAD}.loose_child": _classified_spec("dependent", f"{BAD}.approved_root"),
                f"{BAD}.missing": _GOOD_TENANT,
                f"{BAD}.definer_view": Table("view"),
                f"{BAD}.wide_view": Table("view"),
                f"{BAD}.not_a_view_spec": _GOOD_TENANT,
                f"{BAD}.stray": Table("view"),
                f"{BAD}.no_barrier": Table("barrier"),
                f"{BAD}.invoker_barrier": Table("barrier"),
                f"{BAD}.constant_class": Table("barrier", class_source=f"{BAD}.approved_root"),
                f"{BAD}.unsourced_class": Table("barrier"),
            },
            function_registry={
                f"{BAD}.leaky()": Function(owner="spa_auth_owner", security_definer=True),
                f"{BAD}.absent()": Function(owner="spa_migrator", security_definer=False),
            },
            roots=frozenset({f"{BAD}.approved_root"}),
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
        f"{BAD}.weak_class: dependent needs a classified parent in the registry",
        f"{BAD}.self_classed: not an approved classification root",
        f"{BAD}.loose_child: no key carrying tenant_id and restricted_class to {BAD}.approved_root",
        f"{BAD}.owned_elsewhere: owned by spa_app, not spa_migrator",
        f"{BAD}.public_grant: privilege granted WITH GRANT OPTION",
        f"{BAD}.stray_view: unregistered relation",
        f"{BAD}.definer_view: view must be security_invoker",
        f"{BAD}.wide_view: table grants differ from the registry",
        f"{BAD}.not_a_view_spec: a view must be registered as a view",
        f"{BAD}.stray: registered as a view but isn't one",
        f"{BAD}.no_barrier: barrier view must be security_barrier",
        f"{BAD}.invoker_barrier: barrier view must not be security_invoker",
        f"{BAD}.constant_class: projected restricted_class must come from {BAD}.approved_root",
        f"{BAD}.unsourced_class: barrier view projects restricted_class without a class source",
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
    assert definers == [
        "auth.my_memberships()",
        "auth.lock_my_membership()",
        "spa.case_evidence_state()",
        "spa.case_provenance(uuid,integer)",
        "spa.evidence_provenance()",
        "spa.window_transition(bigint,text,uuid)",
        "spa.anomaly_evidence_state()",
    ]
