"""Class inheritance (AC7, design §7.4) on a controlled SCREENING fixture.

Every production duplicate table is CHECK-constrained to STANDARD, so SCREENING is proven
on a test-only schema: the sources' own columns with no class constraint, row-level
security by ``rls.classification_policy``, and the owner policies and views by the same
``agent_sql`` builders as migration 0014. Reads run as ``spa_agent_ro`` with the agent
transaction's own settings statement and its private release checks.
"""

# The fixture is imported from the ingestion environment and named by ``schema``.
# ruff: noqa: F811
from collections.abc import Iterator, Mapping
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from spa.agent.ports import AgentRefusal, Rows
from spa.db import agent_session
from spa.db.agent_sql import OWNER_READS, VIEWS, owner_policies, views
from spa.db.rls import classification_policy
from tests.integration.db.ingest_env import DATABASE, TENANT_A, ingest_db  # noqa: F401
from tests.integration.db.support import Cluster, connect, require_database, run

require_database()
pytestmark = pytest.mark.integration

SCHEMA = "agent_cls"
CLASSED = ("case_revision", "case_payment", "case_flag")


def _schema_statements() -> list[str]:
    return [
        f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE",
        f"CREATE SCHEMA {SCHEMA}",
        # The sources' own columns, without production's STANDARD-only CHECKs.
        *(
            f"CREATE TABLE {SCHEMA}.{t} AS SELECT {cols} FROM spa.{t} WITH NO DATA"
            for t, cols in OWNER_READS.items()
        ),
        *(f"ALTER TABLE {SCHEMA}.{t} ENABLE ROW LEVEL SECURITY" for t in OWNER_READS),
        *(f"ALTER TABLE {SCHEMA}.{t} FORCE ROW LEVEL SECURITY" for t in OWNER_READS),
        *(classification_policy(f"{SCHEMA}.{t}") for t in CLASSED),
        f"GRANT USAGE ON SCHEMA {SCHEMA} TO spa_view_owner",
        *(
            f"GRANT SELECT ({cols}) ON {SCHEMA}.{t} TO spa_view_owner"
            for t, cols in OWNER_READS.items()
        ),
        *owner_policies(SCHEMA),
        *views(SCHEMA),
        f"GRANT USAGE ON SCHEMA {SCHEMA} TO spa_agent_ro",
        *(f"GRANT SELECT ON {SCHEMA}.{v} TO spa_agent_ro" for v in VIEWS),
        f"GRANT CREATE ON SCHEMA {SCHEMA} TO spa_view_owner",
        *(f"ALTER VIEW {SCHEMA}.{v} OWNER TO spa_view_owner" for v in VIEWS),
        f"REVOKE CREATE ON SCHEMA {SCHEMA} FROM spa_view_owner",
    ]


async def _admin(cluster: Cluster, *statements: str, **params: Any) -> None:
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        for statement in statements:
            await admin.execute(text(statement), params)


@pytest.fixture
def schema(cluster: Cluster, ingest_db: str) -> Iterator[Cluster]:
    run(_admin(cluster, *_schema_statements()))
    try:
        yield cluster
    finally:
        run(_admin(cluster, f"DROP SCHEMA IF EXISTS {SCHEMA} CASCADE"))


async def _case(cluster: Cluster, case_class: str, members: list[str], flag: str) -> UUID:
    """A case at revision 1 of ``case_class``, its members' classes and its flag's class."""
    case_id = uuid4()
    payments = [uuid4() for _ in members]
    statements = [
        f"INSERT INTO {SCHEMA}.source_manifest VALUES (:t, :m, 'synthetic', NULL)",
        f"INSERT INTO {SCHEMA}.case_revision VALUES (:t, :c, 1, 'SAME_SUPPLIER', 'HIGH', "
        "1250.00, :n, 0, 1250.00, '{}', :cc)",
    ]
    params: dict[str, Any] = {"t": TENANT_A, "m": uuid4(), "c": case_id, "n": len(members),
                              "cc": case_class, "fc": flag}  # fmt: skip
    for i, (payment, member_class) in enumerate(zip(payments, members, strict=True)):
        params[f"p{i}"], params[f"k{i}"] = payment, member_class
        statements += [
            f"INSERT INTO {SCHEMA}.payment VALUES (:t, :p{i}, :m, DATE '2026-09-02', "
            f"DATE '2026-09-01', {i + 1}, 'synthetic', 'Acme Widgets Ltd')",
            f"INSERT INTO {SCHEMA}.case_payment VALUES (:t, :c, 1, :p{i}, "
            f"'{'ORIGINAL' if i == 0 else 'COPY'}', 1250.00, 'NONE', 'ROW', NULL, :k{i})",
        ]
    statements.append(
        f"INSERT INTO {SCHEMA}.case_flag VALUES (:t, :c, 1, '{'ab' * 32}', "
        "'SAME_SUPPLIER_WINDOW', 'CANDIDATE', :p0, :p1, 'NONE', NULL, 'HIGH', :fc)"
    )
    await _admin(cluster, *statements, **params)
    return case_id


async def _read(
    cluster: Cluster, case_id: UUID, pinned: str, screening: bool
) -> tuple[Rows | AgentRefusal, list[Mapping[str, Any]]]:
    """Steps 7-12 of the agent transaction over the fixture, as ``spa_agent_ro``."""
    async with connect(cluster, "spa_worker", database=DATABASE) as worker, worker.begin():
        await worker.execute(agent_session._READ_ONLY)
        await worker.execute(agent_session._ROLE)
        await worker.execute(
            agent_session._AGENT_SETTINGS,
            {
                "tenant": str(TENANT_A),
                "screening": "on" if screening else "off",
                "case_id": str(case_id),
                "revision": "1",
            },
        )
        provenance = list(
            await worker.execute(
                text(f"SELECT provenance, restricted_class FROM {SCHEMA}.agent_case")
            )
        )
        members = [
            dict(r._mapping)
            for r in await worker.execute(
                text(f"SELECT payment_id, restricted_class FROM {SCHEMA}.agent_member")
            )
        ]
        flags = [
            dict(r._mapping)
            for r in await worker.execute(
                text(f"SELECT pair_key, restricted_class FROM {SCHEMA}.agent_flag")
            )
        ]
        await worker.rollback()
    pin = agent_session._Pin(case_id, 1, "REVIEW_REQUIRED", pinned, screening)
    rows: list[Mapping[str, Any]] = [*members, *flags]
    released = agent_session._released(agent_session._Read(pin, provenance, rows), 50)
    return released, rows


async def test_screening_case_with_permission_visible(schema: Cluster) -> None:
    case_id = await _case(schema, "SCREENING", ["SCREENING", "SCREENING"], "SCREENING")
    released, rows = await _read(schema, case_id, "SCREENING", screening=True)
    assert isinstance(released, Rows) and len(released.rows) == 3  # two members, one flag
    assert {r["restricted_class"] for r in rows} == {"SCREENING"}


async def test_screening_case_without_permission_refused(schema: Cluster) -> None:
    case_id = await _case(schema, "SCREENING", ["SCREENING", "SCREENING"], "SCREENING")
    released, rows = await _read(schema, case_id, "SCREENING", screening=False)
    assert released is AgentRefusal.CASE_NOT_VISIBLE and rows == []


async def test_compliance_requester_on_standard_case_sees_no_screening_rows(
    schema: Cluster,
) -> None:
    # A STANDARD case is pinned with screening off even for a compliance reviewer (§7.4),
    # so a SCREENING row planted in it is never visible.
    case_id = await _case(schema, "STANDARD", ["STANDARD", "STANDARD", "SCREENING"], "STANDARD")
    released, rows = await _read(schema, case_id, "STANDARD", screening=False)
    assert isinstance(released, Rows) and len(released.rows) == 3  # two members, one flag
    assert {r["restricted_class"] for r in rows} == {"STANDARD"}
    # The control: with screening on, the planted row is there and refuses the release.
    leaked, rows = await _read(schema, case_id, "STANDARD", screening=True)
    assert "SCREENING" in {r["restricted_class"] for r in rows}
    assert leaked is AgentRefusal.CLASS_MISMATCH


async def test_row_class_other_than_pinned_is_class_mismatch(schema: Cluster) -> None:
    case_id = await _case(schema, "SCREENING", ["SCREENING", "STANDARD"], "SCREENING")
    released, _ = await _read(schema, case_id, "SCREENING", screening=True)
    assert released is AgentRefusal.CLASS_MISMATCH  # a STANDARD member is never relabelled
    # Rows of the pinned class, but the case's own class differs: still refused.
    other = await _case(schema, "STANDARD", ["SCREENING", "SCREENING"], "SCREENING")
    pinned_wrong, rows = await _read(schema, other, "SCREENING", screening=True)
    assert {r["restricted_class"] for r in rows} == {"SCREENING"}
    assert pinned_wrong is AgentRefusal.CLASS_MISMATCH


async def test_production_case_constraints_unchanged(schema: Cluster) -> None:
    async with connect(schema, "admin", database=DATABASE) as admin:
        result = await admin.execute(
            text(
                "SELECT r.relname AS tbl FROM pg_constraint c "
                "JOIN pg_class r ON r.oid = c.conrelid "
                "WHERE c.contype = 'c' AND c.connamespace = 'spa'::regnamespace "
                "AND pg_get_constraintdef(c.oid) LIKE '%restricted_class = ''STANDARD''%' "
                "AND pg_get_constraintdef(c.oid) NOT LIKE '%SCREENING%'"
            )
        )
        constrained = {r.tbl for r in result}
    assert {*CLASSED, "review_case"} <= constrained


async def test_projected_class_matches_its_protected_source(schema: Cluster) -> None:
    # Each view's restricted_class is its own protected source row's, never another's or a
    # constant: a SCREENING case with one STANDARD member and a STANDARD flag shows each.
    case_id = await _case(schema, "SCREENING", ["SCREENING", "STANDARD"], "STANDARD")
    _, rows = await _read(schema, case_id, "SCREENING", screening=True)
    async with connect(schema, "admin", database=DATABASE) as admin:
        sources = {
            (row[0], str(row[1])): row[2]
            for row in await admin.execute(
                text(
                    f"SELECT 'case', case_id::text, restricted_class FROM {SCHEMA}.case_revision "
                    f"UNION ALL SELECT 'member', payment_id::text, restricted_class "
                    f"FROM {SCHEMA}.case_payment "
                    f"UNION ALL SELECT 'flag', pair_key, restricted_class FROM {SCHEMA}.case_flag"
                )
            )
        }
    seen = {
        ("member", str(r["payment_id"])) if "payment_id" in r else ("flag", r["pair_key"]): r[
            "restricted_class"
        ]
        for r in rows
    }
    async with connect(schema, "spa_worker", database=DATABASE) as worker, worker.begin():
        await worker.execute(agent_session._READ_ONLY)
        await worker.execute(agent_session._ROLE)
        await worker.execute(
            agent_session._AGENT_SETTINGS,
            {"tenant": str(TENANT_A), "screening": "on", "case_id": str(case_id), "revision": "1"},
        )
        [(case_class,)] = await worker.execute(
            text(f"SELECT restricted_class FROM {SCHEMA}.agent_case")
        )
        await worker.rollback()
    seen[("case", str(case_id))] = case_class
    assert len(seen) == 4  # the case, two members and the flag
    assert {k: sources[k] for k in seen} == seen
    assert sorted(seen.values()) == ["SCREENING", "SCREENING", "STANDARD", "STANDARD"]
