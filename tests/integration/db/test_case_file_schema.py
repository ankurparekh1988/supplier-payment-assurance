"""Migration 0015: the case-file tables, their keys, grants and policies, under real logins."""

from typing import Any
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from spa.db import preflight
from spa.db.qualify import qualify
from tests.integration.db import catalog
from tests.integration.db.case_file_env import (
    INSERT_DRAFT,
    INSERT_EVIDENCE,
    INSERT_RUN,
    as_role,
    bound,
    digest,
    draft_values,
    insert_draft,
    insert_run,
    requested,
    run_values,
)
from tests.integration.db.ingest_env import (  # noqa: F401
    DATABASE,
    TENANT_B,
    ingest_db,
)
from tests.integration.db.people import ANALYST, ANALYST_2
from tests.integration.db.registry import SCHEMAS, TABLES
from tests.integration.db.support import connect, migrate, require_database, sqlstate
from tests.integration.db.test_investigations import (  # noqa: F401
    Inv,
    built,
    inv,
)

require_database()
pytestmark = pytest.mark.integration


@pytest.fixture
def cf(inv: Inv) -> Inv:  # noqa: F811
    """The investigation environment, once per test."""
    return inv


NEW = ("agent_run", "evidence_registration", "case_file_draft")
LOGINS = frozenset({"spa_app", "spa_worker", "spa_dispatcher", "spa_scanner"})
WORKER_RUN_SELECT = {
    "tenant_id", "run_id", "investigation_id", "case_id", "revision_no", "restricted_class",
    "run_no", "attempt", "requester_directory", "requester_oid", "case_status",
    "case_version", "build_id", "build_generation", "approval_digest", "runner_outcome",
}  # fmt: skip
OUTCOME = {
    "runner_outcome", "outcome_code", "failure_codes", "model", "model_calls", "tool_calls",
    "prompt_tokens", "completion_tokens", "reasoning_tokens", "reserved_micro",
    "settled_micro", "latency_ms", "generated_at",
}  # fmt: skip
WORKER_DRAFT_SELECT = {
    "tenant_id", "run_id", "status", "revision_no", "case_version", "build_id",
    "candidate_digest",
}  # fmt: skip
APP_DRAFT_SELECT = {
    "tenant_id", "run_id", "status", "requester_directory", "requester_oid", "assessment",
    "claims", "reasoning", "missing", "next_steps", "limitations", "model", "prompt_version",
    "generated_at", "revision_no", "build_id", "case_version",
}  # fmt: skip
PUBLISH = text(
    "UPDATE spa.case_file_draft SET status = 'PUBLISHED', published_at = clock_timestamp() "
    "WHERE run_id = :r"
)
OUTCOME_SET = text(
    "UPDATE spa.agent_run SET runner_outcome = :o, outcome_code = :o, "
    "generated_at = clock_timestamp() WHERE run_id = :r"
)


def _ok(cf: Inv, *args: str) -> None:
    result = migrate(cf.cluster, *args, database=DATABASE)
    assert result.returncode == 0, result.stderr


async def _admitted(cf: Inv) -> None:
    async with connect(cf.cluster, "spa_migrator", database=DATABASE) as migrator:
        await migrator.run_sync(preflight.check_catalog)  # raises on any problem
        assert await catalog.check(migrator, SCHEMAS) == []
    async with connect(cf.cluster, "admin", database=DATABASE) as admin:
        assert await qualify(admin, LOGINS) == []


async def _tables(cf: Inv) -> set[str]:
    found = await cf.sql(
        "SELECT relname FROM pg_class WHERE relnamespace = 'spa'::regnamespace "
        "AND relname = ANY(:n)",
        n=list(NEW),
    )
    return {r.relname for r in found}


async def _columns(cf: Inv, role: str, table: str, privilege: str) -> set[str]:
    found = await cf.sql(
        "SELECT column_name FROM information_schema.column_privileges "
        "WHERE table_schema = 'spa' AND table_name = :t AND grantee = :g "
        "AND privilege_type = :p",
        t=table,
        g=role,
        p=privilege,
    )
    return {r.column_name for r in found}


async def _table_grants(cf: Inv, role: str, table: str) -> set[str]:
    found = await cf.sql(
        "SELECT privilege_type FROM information_schema.table_privileges "
        "WHERE table_schema = 'spa' AND table_name = :t AND grantee = :g",
        t=table,
        g=role,
    )
    return {r.privilege_type for r in found}


async def _fails(cf: Inv, role: str, statement: Any, params: dict[str, Any], **kw: Any) -> str:
    """Run one statement as ``role`` and return the SQLSTATE it must fail with."""
    with pytest.raises(DBAPIError) as caught:
        async with as_role(cf, role, **kw) as connection:
            await connection.execute(statement, params)
    state = sqlstate(caught.value)
    assert state is not None, caught.value
    return state


async def test_up_down_up_on_a_populated_database_keeps_preflight_clean(cf: Inv) -> None:
    r = await requested(cf)
    _ok(cf, "downgrade", "0014")
    assert await _tables(cf) == set()
    assert len(await cf.sql("SELECT 1 FROM spa.investigation")) == 1  # the data survived
    _ok(cf, "upgrade", "head")
    await _admitted(cf)
    await insert_run(cf, r)
    # A recorded run refuses the downgrade, which rolls back whole.
    assert migrate(cf.cluster, "downgrade", "0014", database=DATABASE).returncode != 0
    assert await _tables(cf) == set(NEW)
    assert len(await cf.sql("SELECT 1 FROM spa.agent_run")) == 1


async def test_composite_keys_refuse_a_mismatched_case_revision_or_class(cf: Inv) -> None:
    r = await requested(cf)
    other = cf.cases_a[1].id
    assert await _fails(cf, "spa_worker", INSERT_RUN, bound(run_values(r, case_id=other))) == (
        "23503"
    )
    assert await _fails(
        cf, "spa_worker", INSERT_RUN, bound(run_values(r, restricted_class="SCREENING"))
    ) in {"23514", "42501"}
    await insert_run(cf, r)
    for changes in ({"revision_no": r.head.revision_no + 1}, {"case_id": other}):
        values = bound(draft_values(r, **changes))
        assert await _fails(cf, "spa_worker", INSERT_DRAFT, values) == "23503"
    evidence = {
        "tenant_id": r.row.tenant_id, "run_id": r.rid, "evidence_id": f"ev1:{digest('e')}",
        "investigation_id": r.row.id, "case_id": r.row.case_id,
        "revision_no": r.head.revision_no + 1,
    }  # fmt: skip
    assert await _fails(cf, "spa_worker", INSERT_EVIDENCE, evidence) == "23503"


async def test_registry_and_class_parent_for_the_three_tables(cf: Inv) -> None:
    parents = {t: TABLES[f"spa.{t}"].class_parent for t in NEW}
    assert parents == {
        "agent_run": "spa.investigation",
        "evidence_registration": "spa.agent_run",
        "case_file_draft": "spa.agent_run",
    }
    assert all(TABLES[f"spa.{t}"].classification == "dependent" for t in NEW)
    async with connect(cf.cluster, "spa_migrator", database=DATABASE) as migrator:
        assert await catalog.check(migrator, SCHEMAS) == []


async def test_worker_column_grants_are_exactly_the_required_set(cf: Inv) -> None:
    for table in NEW:
        assert await _table_grants(cf, "spa_worker", table) == {"INSERT"}
    assert await _columns(cf, "spa_worker", "agent_run", "SELECT") == WORKER_RUN_SELECT
    assert await _columns(cf, "spa_worker", "agent_run", "UPDATE") == OUTCOME
    assert await _columns(cf, "spa_worker", "case_file_draft", "SELECT") == WORKER_DRAFT_SELECT
    assert await _columns(cf, "spa_worker", "case_file_draft", "UPDATE") == {
        "status",
        "published_at",
    }
    assert await _columns(cf, "spa_worker", "evidence_registration", "SELECT") == {
        "tenant_id",
        "run_id",
        "evidence_id",
    }
    assert await _columns(cf, "spa_worker", "evidence_registration", "UPDATE") == set()


async def test_app_grants_are_the_listed_draft_columns_only(cf: Inv) -> None:
    assert await _table_grants(cf, "spa_app", "case_file_draft") == set()
    assert await _columns(cf, "spa_app", "case_file_draft", "SELECT") == APP_DRAFT_SELECT
    for privilege in ("INSERT", "UPDATE"):
        assert await _columns(cf, "spa_app", "case_file_draft", privilege) == set()
    for table in ("agent_run", "evidence_registration"):
        assert await _table_grants(cf, "spa_app", table) == set()
        assert await _columns(cf, "spa_app", table, "SELECT") == set()


async def test_runner_outcome_is_write_once(cf: Inv) -> None:
    r = await requested(cf)
    await insert_run(cf, r)
    async with as_role(cf, "spa_worker", commit=True) as worker:
        await worker.execute(OUTCOME_SET, {"o": "drafted", "r": r.rid})
    assert await _fails(cf, "spa_worker", OUTCOME_SET, {"o": "failed", "r": r.rid}) == "P0001"
    binding = text("UPDATE spa.agent_run SET case_version = case_version + 1 WHERE run_id = :r")
    assert await _fails(cf, "spa_worker", binding, {"r": r.rid}) == "42501"
    await insert_draft(cf, r)
    async with as_role(cf, "spa_worker", commit=True) as worker:
        await worker.execute(PUBLISH, {"r": r.rid})
    again = text("UPDATE spa.case_file_draft SET status = 'PENDING', published_at = NULL")
    assert await _fails(cf, "spa_worker", again, {}) == "P0001"
    [row] = await cf.sql("SELECT runner_outcome, status FROM spa.agent_run JOIN "
                          "spa.case_file_draft USING (tenant_id, run_id)")  # fmt: skip
    assert tuple(row) == ("drafted", "PUBLISHED")


async def test_approval_digest_is_unique_per_tenant(cf: Inv) -> None:
    r = await requested(cf)
    first = await insert_run(cf, r)
    second = run_values(r, attempt=r.row.attempt + 1, run_id=uuid4())
    assert second["approval_digest"] == first["approval_digest"]
    assert await _fails(cf, "spa_worker", INSERT_RUN, bound(second)) == "23505"


async def test_app_reads_zero_pending_drafts(cf: Inv) -> None:
    r = await requested(cf)
    await insert_run(cf, r)
    await insert_draft(cf, r)
    async with as_role(cf, "spa_app", oid=ANALYST) as app:
        found = await app.execute(text("SELECT run_id FROM spa.case_file_draft"))
        assert found.all() == []


async def test_app_is_denied_agent_run_and_evidence_registration(cf: Inv) -> None:
    for table in ("agent_run", "evidence_registration"):
        statement = text(f"SELECT run_id FROM spa.{table}")
        assert await _fails(cf, "spa_app", statement, {}, oid=ANALYST) == "42501"


async def test_app_reads_published_projection_fields_including_model_prompt_version_and_generated_at(  # noqa: E501
    cf: Inv,
) -> None:
    r = await requested(cf)
    await insert_run(cf, r)
    values = await insert_draft(cf, r)
    columns = ", ".join(sorted(APP_DRAFT_SELECT))
    read = text(f"SELECT {columns} FROM spa.case_file_draft")
    async with as_role(cf, "spa_app", oid=ANALYST) as app:
        assert (await app.execute(read)).all() == []  # pending: no one reads it yet
    async with as_role(cf, "spa_worker", commit=True) as worker:
        await worker.execute(PUBLISH, {"r": r.rid})
    async with as_role(cf, "spa_app", oid=ANALYST) as app:
        [row] = (await app.execute(read)).mappings().all()
    assert (row["model"], row["prompt_version"]) == (values["model"], values["prompt_version"])
    assert row["generated_at"] == values["generated_at"]
    assert row["missing"] == values["missing"] and row["status"] == "PUBLISHED"
    async with as_role(cf, "spa_app", oid=ANALYST_2) as app:
        # A colleague in the same tenant reads it too (0016); another tenant never does.
        assert len((await app.execute(read)).all()) == 1
    private = text("SELECT draft FROM spa.case_file_draft")
    assert await _fails(cf, "spa_app", private, {}, oid=ANALYST) == "42501"


async def test_foreign_tenant_and_class_denied(cf: Inv) -> None:
    r = await requested(cf)
    await insert_run(cf, r)
    await insert_draft(cf, r)
    async with as_role(cf, "spa_worker", tenant=TENANT_B) as worker:
        for table in NEW:
            statement = text(f"SELECT run_id FROM spa.{table}")
            assert (await worker.execute(statement)).all() == []
    values = bound(
        run_values(r, attempt=r.row.attempt + 1, run_id=uuid4(), approval_digest=digest("b"))
    )
    assert await _fails(cf, "spa_worker", INSERT_RUN, values, tenant=TENANT_B) == "42501"
    screening = bound(draft_values(r, restricted_class="SCREENING"))
    assert await _fails(cf, "spa_worker", INSERT_DRAFT, screening) in {"23514", "42501"}


async def test_agent_role_reads_nothing(cf: Inv) -> None:
    for table in NEW:
        statement = text(f"SELECT run_id FROM spa.{table}")
        assert await _fails(cf, "spa_agent_ro", statement, {}) == "42501"


async def test_worker_reads_pending(cf: Inv) -> None:
    r = await requested(cf)
    await insert_run(cf, r)
    await insert_draft(cf, r)
    async with as_role(cf, "spa_worker") as worker:
        found = await worker.execute(
            text("SELECT status, candidate_digest FROM spa.case_file_draft WHERE run_id = :r"),
            {"r": r.rid},
        )
        assert [tuple(x) for x in found] == [("PENDING", digest("candidate"))]


async def test_0014_to_0015_with_the_agent_views_present_keeps_preflight_and_qualification_clean(
    cf: Inv,
) -> None:
    await requested(cf)  # a populated 0014 database: cases, an investigation, the views
    _ok(cf, "downgrade", "0014")
    views = await cf.sql(
        "SELECT count(*) AS n FROM pg_class WHERE relnamespace = 'spa'::regnamespace "
        "AND relname IN ('agent_case', 'agent_member', 'agent_flag')"
    )
    assert views[0].n == 3
    _ok(cf, "upgrade", "head")
    await _admitted(cf)
    _ok(cf, "upgrade", "head")  # the second upgrade: preflight at head admits the new tables
    _ok(cf, "downgrade", "0014")
    _ok(cf, "upgrade", "head")
    await _admitted(cf)
    owners = await cf.sql(
        "SELECT c.relname, pg_get_userbyid(c.relowner) AS owner FROM pg_class c "
        "WHERE c.relnamespace = 'spa'::regnamespace AND c.relkind IN ('r', 'v') "
        "AND (pg_get_userbyid(c.relowner) = 'spa_view_owner' OR c.relname = ANY(:n)) "
        "ORDER BY 1",
        n=list(NEW),
    )
    assert [tuple(o) for o in owners] == [
        ("agent_case", "spa_view_owner"),
        ("agent_flag", "spa_view_owner"),
        ("agent_member", "spa_view_owner"),
        ("agent_rule", "spa_view_owner"),  # at head, migration 0021's views too
        ("agent_rule_query", "spa_view_owner"),
        ("agent_run", "spa_migrator"),
        ("case_file_draft", "spa_migrator"),
        ("evidence_registration", "spa_migrator"),
    ]
    stored = await cf.sql(
        "SELECT table_name FROM information_schema.columns WHERE table_schema = 'spa' "
        "AND column_name = 'restricted_class' AND is_nullable = 'NO' "
        "AND table_name = ANY(:n) ORDER BY 1",
        n=list(NEW),
    )
    assert [s.table_name for s in stored] == sorted(NEW)
