"""Migration 0014: the agent's views, their owner, and what the agent role can't do.

The agent role reads three security-barrier views and nothing else. Rows come only for
the pinned tenant, case and revision, in member or service mode.
"""

from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from datetime import date
from importlib import import_module
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.db import agent_sql, context, preflight
from spa.db.qualify import qualify
from tests.integration.db import catalog
from tests.integration.db.case_env import THREE, TWO_CASES, builder, cases, covered_world
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.registry import SCHEMAS
from tests.integration.db.support import connect, migrate, require_database, sqlstate

require_database()
pytestmark = pytest.mark.integration

LOGINS = frozenset({"spa_app", "spa_worker", "spa_dispatcher", "spa_scanner"})
"""The logins a provisioned local database lets in (as test_qualify)."""
PROVENANCE_0012 = import_module("spa.db.migrations.versions.0012_case_provenance")
VIEWS = ("spa.agent_case", "spa.agent_member", "spa.agent_flag")
FUNCTIONS = (
    "spa.case_evidence_state()",
    "spa.case_provenance(uuid, integer)",
    "auth.lock_my_membership()",
    "spa.window_admit(boolean)",
)
BASE_TABLES = ("case_revision", "case_payment", "case_flag", "payment", "review_case")
_WRITES = {
    "INSERT": "INSERT INTO spa.{t} (tenant_id) VALUES ('{tenant}')",
    "UPDATE": "UPDATE spa.{t} SET tenant_id = tenant_id",
    "DELETE": "DELETE FROM spa.{t}",
    "SELECT": "SELECT tenant_id FROM spa.{t}",
}


@asynccontextmanager
async def as_agent(
    env: Env,
    tenant: UUID,
    case: UUID,
    revision: int,
    *,
    mode: context.AuthMode = context.AuthMode.MEMBER,
    overrides: Mapping[str, str] | None = None,
) -> AsyncIterator[AsyncConnection]:
    """The worker's transaction, in the tenant's context and the agent role, rolled back.

    ``overrides`` replaces settings after the context is applied, to blank one out.
    """
    engagement = None
    if mode is context.AuthMode.AUDITOR:
        engagement = context.Engagement(
            uuid4(), date(2000, 1, 1), date(2099, 12, 31), frozenset({"payment"})
        )
    settings = {"app.agent_case": str(case), "app.agent_revision": str(revision)}
    settings.update(overrides or {})
    async with connect(env.cluster, "spa_worker", database=DATABASE) as worker:
        await worker.begin()
        await context.apply(worker, context.TenantContext(tenant, mode, engagement=engagement))
        for key, value in settings.items():
            await worker.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value})
        await worker.execute(text("SET LOCAL ROLE spa_agent_ro"))
        try:
            yield worker
        finally:
            await worker.rollback()


async def _counts(agent: AsyncConnection) -> tuple[int, ...]:
    return tuple(
        [(await agent.execute(text(f"SELECT count(*) FROM {view}"))).scalar_one() for view in VIEWS]
    )


async def _built(env: Env, september: list[list[str]], tenant: UUID = TENANT_A) -> list[Any]:
    await covered_world(env, september, tenant)
    result = await builder(env).run(tenant)
    assert result.outcome.value == "SEALED", result
    return [c for c in await cases(env) if c.id in await _tenant_case_ids(env, tenant)]


async def _tenant_case_ids(env: Env, tenant: UUID) -> set[UUID]:
    found = await env.sql("SELECT id FROM spa.review_case WHERE tenant_id = :t", t=tenant)
    return {r.id for r in found}


async def _flags(env: Env, case: Any) -> int:
    [(n,)] = await env.sql(
        "SELECT count(*) FROM spa.case_flag WHERE case_id = :c AND revision_no = :r",
        c=case.id,
        r=case.revision_no,
    )
    return int(n)


def _ok(env: Env, *args: str) -> None:
    result = migrate(env.cluster, *args, database=DATABASE)
    assert result.returncode == 0, result.stderr


def test_view_payment_class_equals_migration_0012() -> None:
    assert agent_sql.PAYMENT_CLASS == PROVENANCE_0012._CLASS


async def _admitted(env: Env) -> None:
    """A fresh preflight, qualification and catalog conformance all pass."""
    async with connect(env.cluster, "spa_migrator", database=DATABASE) as migrator:
        await migrator.run_sync(preflight.check_catalog)  # raises on any problem
        assert await catalog.check(migrator, SCHEMAS) == []
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        assert await qualify(admin, LOGINS) == []


async def test_0014_on_a_populated_0013_keeps_preflight_qualification_and_a_second_upgrade_clean(
    env: Env,
) -> None:
    [case] = await _built(env, THREE)
    expected = (1, 3, await _flags(env, case))
    assert expected[2] > 0
    _ok(env, "downgrade", "0013")  # preflight runs first, on the populated 0014 database
    _ok(env, "upgrade", "head")  # 0014 on a populated 0013
    await _admitted(env)
    _ok(env, "upgrade", "head")  # the second upgrade: preflight at head admits the views
    async with as_agent(env, TENANT_A, case.id, case.revision_no) as agent:
        assert await _counts(agent) == expected

    _ok(env, "downgrade", "0013")
    gone = await env.sql(
        "SELECT count(*) FROM pg_class WHERE relnamespace = 'spa'::regnamespace "
        "AND relname LIKE 'agent\\_%'"
    )
    assert gone == [(0,)]
    left = await env.sql(
        "SELECT count(*) FROM pg_policies WHERE policyname = 'agent_view_read' "
        "UNION ALL SELECT count(*) FROM information_schema.column_privileges "
        "WHERE grantee IN ('spa_view_owner', 'spa_agent_ro')"
    )
    assert left == [(0,), (0,)]
    _ok(env, "downgrade", "0013")  # a no-op: preflight clean at 0013
    _ok(env, "upgrade", "head")
    _ok(env, "upgrade", "head")  # a no-op: preflight clean at head
    await _admitted(env)

    assert [c.id for c in await cases(env)] == [case.id]  # the case survived both ways
    async with as_agent(env, TENANT_A, case.id, case.revision_no) as agent:
        assert await _counts(agent) == expected


async def test_only_the_owner_create_is_revoked_and_the_migrator_keeps_its_own(env: Env) -> None:
    [row] = await env.sql(
        "SELECT has_schema_privilege('spa_view_owner', 'spa', 'CREATE'), "
        "has_schema_privilege('spa_agent_ro', 'spa', 'CREATE'), "
        "has_schema_privilege('spa_migrator', 'spa', 'CREATE'), "
        "has_schema_privilege('spa_migrator', 'auth', 'CREATE'), "
        "has_schema_privilege('spa_agent_ro', 'auth', 'USAGE')"
    )
    assert tuple(row) == (False, False, True, True, False)
    owners = await env.sql(
        "SELECT c.relname, pg_get_userbyid(c.relowner) FROM pg_class c "
        "WHERE c.relnamespace = 'spa'::regnamespace AND c.relname LIKE 'agent\\_%' "
        "AND c.relkind = 'v' ORDER BY 1"
    )
    assert [tuple(r) for r in owners] == [
        ("agent_case", "spa_view_owner"),
        ("agent_flag", "spa_view_owner"),
        ("agent_member", "spa_view_owner"),
        ("agent_rule", "spa_view_owner"),
        ("agent_rule_query", "spa_view_owner"),
    ]
    barrier = await env.sql(
        "SELECT relname FROM pg_class WHERE relnamespace = 'spa'::regnamespace "
        "AND relname LIKE 'agent\\_%' AND 'security_barrier=true' = ANY(reloptions) ORDER BY 1"
    )
    assert [r.relname for r in barrier] == [
        "agent_case", "agent_flag", "agent_member", "agent_rule", "agent_rule_query",
    ]  # fmt: skip


async def test_agent_cannot_select_or_write_base_tables(env: Env) -> None:
    [case] = await _built(env, THREE)
    tables = await env.sql(
        "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'spa'::regnamespace "
        "AND c.relkind = 'r' AND (has_table_privilege('spa_agent_ro', c.oid, 'SELECT') "
        "OR has_table_privilege('spa_agent_ro', c.oid, 'INSERT') "
        "OR has_table_privilege('spa_agent_ro', c.oid, 'UPDATE') "
        "OR has_table_privilege('spa_agent_ro', c.oid, 'DELETE') "
        "OR has_any_column_privilege('spa_agent_ro', c.oid, 'SELECT'))"
    )
    assert tables == []
    granted = await env.sql(
        "SELECT c.relname FROM pg_class c WHERE c.relnamespace = 'spa'::regnamespace "
        "AND has_table_privilege('spa_agent_ro', c.oid, 'SELECT') ORDER BY 1"
    )
    assert [r.relname for r in granted] == [
        "agent_case", "agent_flag", "agent_member", "agent_rule", "agent_rule_query",
    ]  # fmt: skip
    # And through the real role switch, in a read-write transaction: denied by grants,
    # not by read-only.
    for table in BASE_TABLES:
        for verb, statement in _WRITES.items():
            async with as_agent(env, TENANT_A, case.id, case.revision_no) as agent:
                [(read_only,)] = await agent.execute(text("SHOW transaction_read_only"))
                assert read_only == "off"
                try:
                    await agent.execute(text(statement.format(t=table, tenant=TENANT_A)))
                except Exception as exc:
                    assert sqlstate(exc) == "42501", (table, verb)
                else:
                    pytest.fail(f"{verb} on spa.{table} was allowed")
    writable = await env.sql(
        "SELECT v FROM unnest(CAST(:views AS text[])) v, unnest(ARRAY['INSERT', 'UPDATE', "
        "'DELETE', 'TRUNCATE']) p WHERE has_table_privilege('spa_agent_ro', v, p)",
        views=list(VIEWS),
    )
    assert writable == []
    # The single-table views are automatically updatable, so only the grant stops a write.
    for view in ("spa.agent_case", "spa.agent_flag"):
        async with as_agent(env, TENANT_A, case.id, case.revision_no) as agent:
            try:
                await agent.execute(text(f"DELETE FROM {view}"))
            except Exception as exc:
                assert sqlstate(exc) == "42501", view
            else:
                pytest.fail(f"DELETE on {view} was allowed")


async def test_agent_has_no_execute_on_project_functions(env: Env) -> None:
    [case] = await _built(env, THREE)
    for function in FUNCTIONS:
        [(allowed,)] = await env.sql(
            "SELECT has_function_privilege('spa_agent_ro', :f, 'EXECUTE')", f=function
        )
        assert allowed is False, function
    async with as_agent(env, TENANT_A, case.id, case.revision_no) as agent:
        try:
            await agent.execute(text("SELECT * FROM spa.case_evidence_state()"))
        except Exception as exc:
            assert sqlstate(exc) == "42501"
        else:
            pytest.fail("the agent ran spa.case_evidence_state()")


async def test_views_return_the_pinned_case_and_nothing_without_tenant_case_revision_or_mode(
    env: Env,
) -> None:
    first, second = await _built(env, TWO_CASES)
    flags = await _flags(env, first)
    assert flags > 0 and first.n == 3 and second.id != first.id
    async with as_agent(env, TENANT_A, first.id, first.revision_no) as agent:
        assert await _counts(agent) == (1, 3, flags)
        [row] = await agent.execute(text("SELECT case_id, provenance FROM spa.agent_case"))
        assert (row.case_id, row.provenance) == (first.id, "SYNTHETIC")
        members = await agent.execute(text("SELECT DISTINCT case_id FROM spa.agent_member"))
        assert [r.case_id for r in members] == [first.id]  # never the other case's members
    blanked = [
        {"app.tenant_id": ""},
        {"app.agent_case": ""},
        {"app.agent_revision": ""},
        {"app.agent_revision": str(first.revision_no + 1)},
        {"app.auth_mode": ""},
        {"app.auth_mode": "visitor"},
    ]
    for overrides in blanked:
        async with as_agent(
            env, TENANT_A, first.id, first.revision_no, overrides=overrides
        ) as agent:
            assert await _counts(agent) == (0, 0, 0), overrides


async def test_auditor_mode_and_second_tenant_see_nothing(env: Env) -> None:
    [case_a] = await _built(env, THREE)
    [case_b] = await _built(env, THREE, TENANT_B)
    async with as_agent(env, TENANT_B, case_b.id, case_b.revision_no) as agent:
        assert (await _counts(agent))[:2] == (1, 3)  # the positive control
    async with as_agent(env, TENANT_A, case_b.id, case_b.revision_no) as agent:
        assert await _counts(agent) == (0, 0, 0)
    async with as_agent(
        env, TENANT_A, case_a.id, case_a.revision_no, mode=context.AuthMode.AUDITOR
    ) as agent:
        assert await _counts(agent) == (0, 0, 0)


_ADMISSION = "must be a security_barrier view owned by spa_view_owner"
_BROKEN = {
    # Another view handed to the view owner runs with its owner-rights reads.
    "extra-owner-view": (
        [
            "CREATE VIEW spa.agent_extra AS SELECT 1 AS x",
            "ALTER VIEW spa.agent_extra OWNER TO spa_view_owner",
        ],
        ["DROP VIEW spa.agent_extra"],
        "spa.agent_extra has an unexpected owner",
    ),
    # An agent view owned by the migrator would read past the owner's policies.
    "wrong-owner": (
        ["ALTER VIEW spa.agent_flag OWNER TO spa_migrator"],
        ["ALTER VIEW spa.agent_flag OWNER TO spa_view_owner"],
        f"spa.agent_flag {_ADMISSION}",
    ),
    "missing-barrier": (
        ["ALTER VIEW spa.agent_member RESET (security_barrier)"],
        ["ALTER VIEW spa.agent_member SET (security_barrier = true)"],
        f"spa.agent_member {_ADMISSION}",
    ),
}


@pytest.mark.parametrize("case", list(_BROKEN), ids=list(_BROKEN))
async def test_preflight_refuses_an_extra_owner_view_a_wrong_owner_or_a_missing_barrier(
    env: Env, case: str
) -> None:
    breaks, repairs, expected = _BROKEN[case]
    for statement in breaks:
        await env.sql(statement)
    try:
        result = migrate(env.cluster, "upgrade", "head", database=DATABASE)
        async with connect(env.cluster, "admin", database=DATABASE) as admin:
            problems = await qualify(admin, LOGINS)  # qualification reuses the same check
    finally:
        for statement in repairs:
            await env.sql(statement)
    assert result.returncode == 1
    assert expected in result.stderr
    assert any(expected in p for p in problems), problems
    _ok(env, "upgrade", "head")  # repaired: admitted again


async def test_preflight_refuses_a_table_owned_by_the_view_owner(env: Env) -> None:
    # The view owner may own the agent's views, never a table.
    await env.sql("CREATE TABLE spa.intruder (x int)")
    await env.sql("ALTER TABLE spa.intruder OWNER TO spa_view_owner")
    try:
        result = migrate(env.cluster, "upgrade", "head", database=DATABASE)
    finally:
        await env.sql("DROP TABLE spa.intruder")
    assert result.returncode == 1
    assert "spa.intruder has an unexpected owner" in result.stderr
