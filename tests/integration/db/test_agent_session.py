"""The agent's per-call transaction: order, settings, timeouts, failures and reuse."""

import asyncio
from uuid import UUID

import pytest
from sqlalchemy import text

from spa.agent.ports import AgentRefusal, Rows
from spa.db import agent_session
from spa.db.agent_session import read
from spa.db.window import WINDOW_LOCK_KEY
from spa.db.window_state import Admission
from tests.integration.db.agent_env import agent, built, later, requester, scope_for
from tests.integration.db.case_env import THREE
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration

SETTINGS = text(
    "SELECT current_user AS who, current_setting('transaction_read_only') AS read_only, "
    "(SELECT setting::int FROM pg_settings WHERE name = 'statement_timeout') AS statement_ms, "
    "(SELECT setting::int FROM pg_settings WHERE name = 'lock_timeout') AS lock_ms, "
    "current_setting('app.tenant_id') AS tenant, current_setting('app.auth_mode') AS mode, "
    "current_setting('app.perm_screening') AS screening, "
    "current_setting('app.agent_case') AS case_id, "
    "current_setting('app.agent_revision') AS revision, restricted_class FROM spa.agent_case"
)
MEMBERS = text("SELECT payment_id, restricted_class FROM spa.agent_member ORDER BY payment_id")
SLOW = text("SELECT restricted_class, pg_sleep(3) AS slept FROM spa.agent_case")
PAUSE = text("SELECT restricted_class, pg_sleep(0.6) AS slept FROM spa.agent_case")


async def _one_case(env: Env, tenant: UUID = TENANT_A) -> tuple[UUID, UUID]:
    [case] = await built(env, THREE, tenant)
    return case.id, await requester(env, tenant)


def _rows(result: object) -> Rows:
    assert isinstance(result, Rows), result
    return result


async def test_settings_are_set_and_verified_after_the_role_switch(env: Env) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    async with agent(env) as (engine, _):
        result = _rows(await read(engine, scope, SETTINGS, {}, cap=5))
    [row] = result.rows
    assert row["who"] == "spa_agent_ro"
    assert row["read_only"] == "on"
    assert (row["tenant"], row["mode"], row["screening"]) == (str(TENANT_A), "member", "off")
    assert (row["case_id"], row["revision"]) == (str(case_id), str(scope.revision_no))
    assert result.status == scope.status


async def test_statement_timeout_is_min_of_two_seconds_and_remaining(env: Env) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    async with agent(env) as (engine, _):
        far = _rows(await read(engine, later(scope, 60), SETTINGS, {}, cap=5)).rows[0]
        near = _rows(await read(engine, later(scope, 0.9), SETTINGS, {}, cap=5)).rows[0]
    assert (far["statement_ms"], far["lock_ms"]) == (2000, 1000)
    assert 300 < int(str(near["statement_ms"])) <= 900
    assert 300 < int(str(near["lock_ms"])) <= 900


async def test_a_slow_template_trips_the_timeout_and_invalidates(env: Env) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    async with agent(env) as (engine, pool):
        assert await read(engine, scope, SLOW, {}, cap=5) is AgentRefusal.TOOL_FAILED
        assert pool.invalidations == 1
        _rows(await read(engine, scope, MEMBERS, {}, cap=5))  # a new connection
        assert pool.connects == 2


@pytest.mark.parametrize(
    ("constant", "replacement"),
    [
        ("_ROLE", "SELECT 1"),
        ("_READ_ONLY", "SELECT 1"),
        (
            "_AGENT_SETTINGS",
            "SELECT set_config('app.tenant_id', :tenant, true), "
            "set_config('app.auth_mode', 'member', true), "
            "set_config('app.perm_screening', :screening, true), "
            "set_config('app.agent_case', :case_id, true)",
        ),
    ],
    ids=["role", "read-write", "missing-setting"],
)
async def test_assertion_trips_on_wrong_role_read_write_or_missing_setting(
    env: Env, monkeypatch: pytest.MonkeyPatch, constant: str, replacement: str
) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    async with agent(env) as (engine, pool):
        _rows(await read(engine, scope, MEMBERS, {}, cap=5))  # the positive control
        monkeypatch.setattr(agent_session, constant, text(replacement))
        assert await read(engine, scope, MEMBERS, {}, cap=5) is AgentRefusal.TOOL_FAILED
        assert pool.invalidations == 1


async def test_reset_failure_closes_the_connection(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    async with agent(env) as (engine, pool):
        with monkeypatch.context() as patched:
            patched.setattr(agent_session, "_DISCARD", text("SELECT 1/0"))
            assert await read(engine, scope, MEMBERS, {}, cap=5) is AgentRefusal.TOOL_FAILED
        assert (pool.connects, pool.invalidations) == (1, 1)
        _rows(await read(engine, scope, MEMBERS, {}, cap=5))
        assert pool.connects == 2


async def test_reuse_after_discard_all_with_a_second_tenant_and_a_repeated_statement(
    env: Env,
) -> None:
    case_a, oid_a = await _one_case(env)
    case_b, oid_b = await _one_case(env, TENANT_B)
    scope_a = await scope_for(env, case_a, oid_a)
    scope_b = await scope_for(env, case_b, oid_b, TENANT_B)
    expected = {}
    for tenant, case in ((TENANT_A, case_a), (TENANT_B, case_b)):
        found = await env.sql(
            "SELECT payment_id FROM spa.case_payment WHERE tenant_id = :t AND case_id = :c "
            "ORDER BY payment_id",
            t=tenant,
            c=case,
        )
        expected[tenant] = [r.payment_id for r in found]
    assert len(expected[TENANT_A]) == 3 and set(expected[TENANT_A]).isdisjoint(expected[TENANT_B])
    async with agent(env) as (engine, pool):
        for scope in (scope_a, scope_b, scope_a):
            rows = _rows(await read(engine, scope, MEMBERS, {}, cap=5)).rows
            assert [r["payment_id"] for r in rows] == expected[scope.tenant_id]
        assert (pool.connects, pool.invalidations) == (1, 0)  # one connection, reused


async def _window(env: Env, state: str) -> None:
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(
            text("UPDATE spa.window_state SET state = :s, epoch = gen_random_uuid(), seq = 2"),
            {"s": state},
        )


async def test_a_window_transition_committing_during_admission_refuses(env: Env) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    [(before,)] = await env.sql("SELECT state FROM spa.window_state")
    await _window(env, "OPEN")
    try:
        async with agent(env, Admission.NORMAL) as (engine, _):
            _rows(await read(engine, scope, MEMBERS, {}, cap=5))  # admitted while OPEN
            async with connect(env.cluster, "admin", database=DATABASE) as admin:
                await admin.begin()
                await admin.execute(text(f"SELECT pg_advisory_xact_lock({WINDOW_LOCK_KEY})"))
                await admin.execute(text("UPDATE spa.window_state SET state = 'CLOSING'"))
                waiting = asyncio.create_task(read(engine, scope, MEMBERS, {}, cap=5))
                await asyncio.sleep(0.3)  # within the one-second lock timeout
                assert not waiting.done()
                await admin.commit()
            assert await waiting is AgentRefusal.TOOL_FAILED
    finally:
        await _window(env, before)


@pytest.mark.parametrize("sqlstate", ["40001", "40P01"])
async def test_serialization_or_deadlock_is_tool_failed_not_revocation(
    env: Env, monkeypatch: pytest.MonkeyPatch, sqlstate: str
) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    failing = f"DO $$ BEGIN RAISE EXCEPTION USING ERRCODE = '{sqlstate}'; END $$"
    monkeypatch.setattr(agent_session, "_LOCK", text(failing))  # where a revocation shows
    async with agent(env) as (engine, _):
        assert await read(engine, scope, MEMBERS, {}, cap=5) is AgentRefusal.TOOL_FAILED


async def test_case_header_change_between_head_check_and_template_is_never_combined(
    env: Env,
) -> None:
    case_id, oid = await _one_case(env)
    scope = await scope_for(env, case_id, oid)
    changed = "INCOMPLETE" if scope.status == "REVIEW_REQUIRED" else "REVIEW_REQUIRED"

    async def change_status() -> None:
        await asyncio.sleep(0.2)  # after the head check, while the template runs
        async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
            await admin.execute(text("SET LOCAL session_replication_role = replica"))
            await admin.execute(
                text("UPDATE spa.review_case SET status = :s WHERE id = :c"),
                {"s": changed, "c": case_id},
            )

    async with agent(env) as (engine, _):
        result, _ = await asyncio.gather(read(engine, scope, PAUSE, {}, cap=5), change_status())
        assert _rows(result).status == scope.status  # the checked status, never the new one
        assert await read(engine, scope, MEMBERS, {}, cap=5) is AgentRefusal.CASE_CHANGED


async def test_a_pool_wait_ends_at_the_remaining_deadline(env: Env) -> None:
    # The engine holds one connection. Taken elsewhere, the next read waits for it, but
    # never past the run's own deadline (run_deadline) or the pool's 1 s (tool_failed).
    case_id, oid = await _one_case(env)
    async with agent(env) as (engine, _), engine.connect():
        for seconds, expected in (
            (0.3, AgentRefusal.RUN_DEADLINE),
            (5.0, AgentRefusal.TOOL_FAILED),
        ):
            scope = await scope_for(env, case_id, oid, seconds=seconds)
            started = asyncio.get_running_loop().time()
            assert await read(engine, scope, MEMBERS, {}, cap=5) is expected
            waited = asyncio.get_running_loop().time() - started
            assert waited < min(seconds, agent_session.POOL_SECONDS) + 0.5, waited
