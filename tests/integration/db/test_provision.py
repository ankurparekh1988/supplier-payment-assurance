"""Provisioning is safe to rerun and refuses, rather than repairs, anything unsafe."""

import os
import subprocess
import sys
from collections.abc import AsyncIterator

import pytest

from spa.db.auth import password_target
from spa.db.provision import ProvisionError, _set_password, provision
from spa.db.window import Probe, probe_login
from tests.integration.db.support import (
    Cluster,
    connect,
    recreate_database,
    require_database,
    rows,
)

require_database()
pytestmark = pytest.mark.integration


async def _provision(cluster: Cluster, database: str | None = None) -> None:
    async with connect(cluster, "admin", database=database) as admin, admin.begin():
        await provision(admin, cluster.passwords)


async def _role_state(cluster: Cluster) -> list[tuple[object, ...]]:
    async with connect(cluster, "admin") as admin:
        return await rows(
            admin,
            "SELECT r.rolname, r.rolcanlogin, r.rolsuper, r.rolbypassrls, "
            "ARRAY(SELECT g.rolname FROM pg_auth_members AS am JOIN pg_roles AS g "
            "ON g.oid = am.roleid WHERE am.member = r.oid ORDER BY 1) "
            "FROM pg_roles AS r WHERE r.rolname LIKE 'spa\\_%' ORDER BY 1",
        )


async def test_a_rerun_changes_nothing(cluster: Cluster) -> None:
    before = await _role_state(cluster)
    await _provision(cluster)
    assert await _role_state(cluster) == before


@pytest.fixture
async def admin_sql(cluster: Cluster) -> AsyncIterator[list[str]]:
    """Statements to run as admin now, and their undo statements to run afterwards."""
    undo: list[str] = []
    yield undo
    async with connect(cluster, "admin") as admin:
        for statement in undo:
            await admin.exec_driver_sql(statement)
        await admin.commit()


@pytest.mark.parametrize(
    ("change", "revert", "message"),
    [
        (
            "ALTER ROLE spa_scanner CREATEDB",
            "ALTER ROLE spa_scanner NOCREATEDB",
            "role spa_scanner has unsafe attributes",
        ),
        (
            "ALTER ROLE spa_agent_ro LOGIN",
            "ALTER ROLE spa_agent_ro NOLOGIN",
            "role spa_agent_ro has unsafe attributes",
        ),
        (
            "ALTER ROLE spa_app BYPASSRLS",
            "ALTER ROLE spa_app NOBYPASSRLS",
            "role spa_app has unsafe attributes",
        ),
        (
            "ALTER ROLE spa_checkpoint CREATEDB",
            "ALTER ROLE spa_checkpoint NOCREATEDB",
            "role spa_checkpoint has unsafe attributes",
        ),
        (
            "ALTER ROLE spa_checkpoint NOBYPASSRLS",
            "ALTER ROLE spa_checkpoint BYPASSRLS",
            "role spa_checkpoint must bypass row-level security",
        ),
        (
            "GRANT spa_app TO spa_checkpoint",
            "REVOKE spa_app FROM spa_checkpoint",
            "unexpected membership: spa_checkpoint in spa_app",
        ),
        (
            "GRANT pg_read_all_data TO spa_app",
            "REVOKE pg_read_all_data FROM spa_app",
            "unexpected membership: spa_app in pg_read_all_data",
        ),
        (
            "GRANT spa_agent_ro TO spa_worker WITH INHERIT TRUE",
            "GRANT spa_agent_ro TO spa_worker WITH INHERIT FALSE",
            "membership spa_worker in spa_agent_ro has unsafe options",
        ),
    ],
)
async def test_unsafe_roles_are_refused_not_repaired(
    cluster: Cluster, admin_sql: list[str], change: str, revert: str, message: str
) -> None:
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql(change)
        await admin.commit()
    admin_sql.append(revert)
    with pytest.raises(ProvisionError, match=message):
        await _provision(cluster)


async def test_a_schema_owned_by_another_role_is_refused(cluster: Cluster) -> None:
    await recreate_database("spa_provision_it")
    async with connect(cluster, "admin", database="spa_provision_it") as admin:
        await admin.exec_driver_sql("CREATE SCHEMA spa AUTHORIZATION spa_app")
        await admin.commit()
    with pytest.raises(ProvisionError, match="schema spa is owned by spa_app"):
        await _provision(cluster, "spa_provision_it")


async def test_a_failed_password_change_never_shows_the_password(cluster: Cluster) -> None:
    secret = "do-not-print-this-password"
    async with connect(cluster, "admin") as admin, admin.begin():
        with pytest.raises(ProvisionError) as caught:
            await _set_password(admin, "spa_no_such_role", secret)
    assert secret not in str(caught.value)


def test_the_cli_never_prints_passwords(cluster: Cluster) -> None:
    secret = "cli-role-secret-value"
    url = cluster.admin_url().set(password="wrong-admin-password")
    env = {k: v for k, v in os.environ.items() if not k.startswith("SPA_")} | {
        "SPA_PROVISION_DATABASE_URL": url.render_as_string(hide_password=False),
        "SPA_PROVISION_APP_PASSWORD": secret,
    }
    result = subprocess.run(
        [sys.executable, "-m", "spa.db.provision"],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode != 0
    output = result.stdout + result.stderr
    assert secret not in output and "wrong-admin-password" not in output


async def test_the_checkpoint_role_is_the_only_one_bypassing_rls_and_is_fenced(
    cluster: Cluster,
) -> None:
    async with connect(cluster, "admin") as admin:
        found = await rows(
            admin,
            "SELECT rolname, rolcanlogin FROM pg_roles "
            "WHERE rolbypassrls AND rolname LIKE 'spa\\_%' ORDER BY 1",
        )
    assert found == [("spa_checkpoint", False)]


async def test_a_fenced_login_role_is_accepted(cluster: Cluster, admin_sql: list[str]) -> None:
    # The window fences runtime logins with NOLOGIN while it is closed; that is safe.
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql("ALTER ROLE spa_app NOLOGIN")
        await admin.commit()
    admin_sql.append("ALTER ROLE spa_app LOGIN")
    await _provision(cluster)


RUNTIME = ("spa_app", "spa_worker", "spa_dispatcher", "spa_scanner")


async def _fence(cluster: Cluster, admin_sql: list[str], roles: tuple[str, ...]) -> None:
    async with connect(cluster, "admin") as admin:
        for role in roles:
            await admin.exec_driver_sql(f"ALTER ROLE {role} NOLOGIN")
        await admin.commit()
    admin_sql.extend(f"ALTER ROLE {role} LOGIN" for role in roles)


async def _can_login(cluster: Cluster) -> dict[str, bool]:
    async with connect(cluster, "admin") as admin:
        found = await rows(
            admin, "SELECT rolname, rolcanlogin FROM pg_roles WHERE rolname LIKE 'spa\\_%'"
        )
    return {str(name): bool(login) for name, login in found}


async def test_hosted_provisioning_creates_a_runtime_login_fenced_on_the_server(
    cluster: Cluster, admin_sql: list[str]
) -> None:
    await _fence(cluster, admin_sql, RUNTIME)
    # A server where spa_scanner doesn't exist yet. It holds no grants, so it stands in
    # for any runtime login; the real role is put back afterwards.
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql("ALTER ROLE spa_scanner RENAME TO spa_it_scanner_held")
        await admin.commit()
    try:
        async with connect(cluster, "admin") as admin, admin.begin():
            await provision(admin, {}, hosted=True)
        assert {r: login for r, login in (await _can_login(cluster)).items() if r in RUNTIME} == (
            dict.fromkeys(RUNTIME, False)
        )
        # Even with a credential, the new role is refused at login: fenced from creation.
        async with connect(cluster, "admin") as admin:
            await admin.exec_driver_sql("ALTER ROLE spa_scanner PASSWORD 'it-probe-only'")
            await admin.commit()
        url = cluster.url("spa_scanner").set(password=None).render_as_string()
        assert await probe_login(password_target(url, "it-probe-only")) is Probe.DENIED
    finally:
        # Whatever happened above, the original role is back under its own name.
        async with connect(cluster, "admin") as admin:
            await admin.exec_driver_sql(
                "DO $$ BEGIN "
                "IF to_regrole('spa_it_scanner_held') IS NOT NULL THEN "
                "  IF to_regrole('spa_scanner') IS NOT NULL THEN "
                "    DROP OWNED BY spa_scanner; DROP ROLE spa_scanner; "
                "  END IF; "
                "  ALTER ROLE spa_it_scanner_held RENAME TO spa_scanner; "
                "END IF; END $$"
            )
            await admin.commit()


async def test_hosted_provisioning_never_flips_a_runtime_login_that_can_log_in(
    cluster: Cluster, admin_sql: list[str]
) -> None:
    await _fence(cluster, admin_sql, ("spa_app", "spa_dispatcher", "spa_scanner"))
    with pytest.raises(ProvisionError, match="spa_worker can log in"):
        async with connect(cluster, "admin") as admin, admin.begin():
            await provision(admin, {}, hosted=True)
    assert (await _can_login(cluster))["spa_worker"] is True


async def test_hosted_provisioning_creates_the_checkpoint_role_without_bypassing_rls(
    cluster: Cluster, admin_sql: list[str]
) -> None:
    # Azure's Entra administrator can't create a BYPASSRLS role, and hosted runs take no
    # checkpoints: the role exists for its grants, fenced, and bypasses nothing.
    await _fence(cluster, admin_sql, RUNTIME)
    async with connect(cluster, "admin") as admin:
        await admin.exec_driver_sql("ALTER ROLE spa_checkpoint RENAME TO spa_it_checkpoint_held")
        await admin.commit()
    try:
        async with connect(cluster, "admin") as admin, admin.begin():
            await provision(admin, {}, hosted=True)
        async with connect(cluster, "admin") as admin:
            found = await rows(
                admin,
                "SELECT rolbypassrls, rolcanlogin FROM pg_roles WHERE rolname = 'spa_checkpoint'",
            )
        assert found == [(False, False)]
        # A later hosted provisioning accepts it as it is.
        async with connect(cluster, "admin") as admin, admin.begin():
            await provision(admin, {}, hosted=True)
    finally:
        async with connect(cluster, "admin") as admin:
            await admin.exec_driver_sql(
                "DO $$ BEGIN "
                "IF to_regrole('spa_it_checkpoint_held') IS NOT NULL THEN "
                "  IF to_regrole('spa_checkpoint') IS NOT NULL THEN "
                "    DROP OWNED BY spa_checkpoint; DROP ROLE spa_checkpoint; "
                "  END IF; "
                "  ALTER ROLE spa_it_checkpoint_held RENAME TO spa_checkpoint; "
                "END IF; END $$"
            )
            await admin.commit()
