"""Migration 0020 proofs: anomaly tables, their guards and evidence currency (SPA-16).

Rows are written directly as the real worker and API logins, so each refusal is the
database's own, and each test commits a valid control in the same fixture.
"""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.db import context
from spa.db.duplicates import PostgresDuplicateStore
from spa.domain import anomalies as anom
from spa.domain import duplicates as dup
from tests.integration.db.case_env import (
    DECIDER_OID,
    DECIDER_TID,
    line,
    published,
    redetect,
)
from tests.integration.db.ingest_env import (
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration

OCTOBER = date(2026, 10, 1)
SEPTEMBER_LINES = [
    line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
    line(2, "Beta Gadgets Ltd", "300.00", "04/09/2026"),
]
TABLES = ("anomaly_run", "anomaly_flag", "anomaly_case", "anomaly_decision")


def _hex() -> str:
    return (uuid4().hex * 2)[:64]


async def _target(env: Env, manifest: UUID) -> tuple[str, UUID]:
    [m] = await env.sql("SELECT source FROM spa.source_manifest WHERE id = :m", m=manifest)
    [run] = await env.sql(
        "SELECT d.id FROM spa.duplicate_run d JOIN spa.duplicate_run_seal s "
        "ON s.tenant_id = d.tenant_id AND s.run_id = d.id "
        "WHERE d.tenant_id = :t AND d.source = :s AND d.period = :p "
        "ORDER BY s.sealed_at DESC, d.id DESC LIMIT 1",
        t=TENANT_A, s=m.source, p=SEPTEMBER,
    )  # fmt: skip
    return m.source, run.id


async def _slots(env: Env, source: str) -> str:
    policy = dup.POLICIES["leeds-spending"]
    found = await PostgresDuplicateStore(env.worker).snapshot(
        TENANT_A, source, anom.scope(policy, SEPTEMBER)
    )
    return json.dumps(
        [
            {
                "period": s.period.isoformat(),
                "state": s.state.value,
                "manifest_id": None if s.manifest_id is None else str(s.manifest_id),
                "rule_fingerprint": s.rule_fingerprint,
            }
            for s in found
        ]
    )


async def insert_run(env: Env, manifest: UUID) -> UUID:
    """Write a run pinned to everything as it stands now, as the worker."""
    source, dup_run = await _target(env, manifest)
    slots = await _slots(env, source)
    run_id = uuid4()
    async with env.worker_transaction() as worker:
        mark = (
            await worker.execute(
                text(
                    "SELECT greatest((SELECT max(created_at) FROM spa.supplier_company), "
                    "(SELECT max(checked_at) FROM spa.company_check))"
                )
            )
        ).scalar()
        await worker.execute(
            text(
                "INSERT INTO spa.anomaly_run (tenant_id, id, manifest_id, source, period, "
                "rule_version, rule_fingerprint, dup_run_id, slots, snapshot_digest, "
                "company_digest, company_watermark, counts, outcome) VALUES (:t, :id, :m, :s, "
                ":p, 'anom/1', :fp, :d, CAST(:slots AS jsonb), :sd, :cd, :w, '{}', 'EVALUATED')"
            ),
            {"t": TENANT_A, "id": run_id, "m": manifest, "s": source, "p": SEPTEMBER,
             "fp": anom.EXPECTED_FINGERPRINT, "d": dup_run, "slots": slots, "sd": _hex(),
             "cd": _hex(), "w": mark},
        )  # fmt: skip
    return run_id


async def insert_case(env: Env, run_id: UUID) -> UUID:
    """Flag Acme's payment in the run and open its case, as the worker."""
    [payment] = await env.sql(
        "SELECT id, amount, source FROM spa.payment WHERE tenant_id = :t AND amount = 1250.00",
        t=TENANT_A,
    )
    case_id = uuid4()
    async with env.worker_transaction() as worker:
        await worker.execute(
            text(
                "INSERT INTO spa.anomaly_flag (tenant_id, id, run_id, payment_id, kind, "
                "severity, outcomes, amount, digest, credit_unresolved) VALUES (:t, :id, :r, "
                ":p, 'UNUSUAL_AMOUNT', 'LOW', '[{}, {}, {}, {}]', :a, repeat('d', 64), false)"
            ),
            {"t": TENANT_A, "id": uuid4(), "r": run_id, "p": payment.id, "a": payment.amount},
        )
        await worker.execute(
            text(
                "INSERT INTO spa.anomaly_case (tenant_id, id, case_key, payment_id, source, "
                "period, status, version, head_run_id, digest, kinds, severity, "
                "credit_unresolved) VALUES (:t, :id, :k, :p, :s, :per, 'REVIEW_REQUIRED', 1, "
                ":r, repeat('d', 64), ARRAY['UNUSUAL_AMOUNT'], 'LOW', false)"
            ),
            {"t": TENANT_A, "id": case_id, "k": _hex(), "p": payment.id, "s": payment.source,
             "per": SEPTEMBER, "r": run_id},
        )  # fmt: skip
    return case_id


@asynccontextmanager
async def as_app(env: Env, tenant: UUID = TENANT_A) -> AsyncIterator[AsyncConnection]:
    """One committed ``spa_app`` transaction in member context."""
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        subject = context.IdentityContext(DECIDER_OID, DECIDER_TID)
        await context.apply(
            app, context.TenantContext(tenant, context.AuthMode.MEMBER, subject=subject)
        )
        yield app


async def decide(env: Env, case_id: UUID, decision: str) -> None:
    """Record a decision and its case transition, as the API role does."""
    status = {
        "NO_ISSUE": "DISMISSED_BY_HUMAN",
        "CREDIT_CLEARED": "DISMISSED_BY_HUMAN",
        "RECOVERY_REQUESTED": "CONFIRMED_BY_HUMAN",
    }.get(decision, "REVIEW_REQUIRED")
    async with as_app(env) as app:
        [case] = await app.execute(
            text("SELECT version, head_run_id, digest FROM spa.anomaly_case WHERE id = :c"),
            {"c": case_id},
        )
        await app.execute(
            text(
                "INSERT INTO spa.anomaly_decision (tenant_id, id, case_id, case_version, "
                "head_run_id, digest, decision, actor_directory, actor_oid, actor_pseudonym, "
                "actor_role, label_source, label_kind, rule_fingerprint, idempotency_key, "
                "request_digest) VALUES (:t, :id, :c, :v, :r, :d, :dec, :tid, :oid, :ps, "
                "'assurance_analyst', 'HUMAN_REVIEW', 'WORKFLOW_DISPOSITION', :fp, "
                "gen_random_uuid(), repeat('b', 64))"
            ),
            {"t": TENANT_A, "id": uuid4(), "c": case_id, "v": case.version,
             "r": case.head_run_id, "d": case.digest, "dec": decision, "tid": DECIDER_TID,
             "oid": DECIDER_OID, "ps": "s1:" + "A" * 43, "fp": anom.EXPECTED_FINGERPRINT},
        )  # fmt: skip
        await app.execute(
            text(
                "UPDATE spa.anomaly_case SET status = :s, version = version + 1, "
                "updated_at = clock_timestamp() WHERE id = :c"
            ),
            {"s": status, "c": case_id},
        )


async def states(env: Env) -> list[Any]:
    async with env.worker_transaction() as worker:
        found = await worker.execute(text("SELECT * FROM spa.anomaly_evidence_state()"))
        return list(found)


def sqlstate(error: pytest.ExceptionInfo[DBAPIError]) -> str:
    return str(getattr(error.value.orig, "sqlstate", ""))


async def world(env: Env) -> tuple[UUID, UUID, UUID]:
    manifest = await published(env, SEPTEMBER_LINES)
    run_id = await insert_run(env, manifest)
    return manifest, run_id, await insert_case(env, run_id)


async def test_anomaly_tables_are_tenant_isolated(env: Env) -> None:
    await world(env)
    for table in TABLES[:3]:
        async with env.worker_transaction(TENANT_A) as worker:
            assert (await worker.execute(text(f"SELECT count(*) FROM spa.{table}"))).scalar()
        async with env.worker_transaction(TENANT_B) as worker:
            assert (await worker.execute(text(f"SELECT count(*) FROM spa.{table}"))).scalar() == 0
        async with as_app(env, TENANT_B) as app:
            assert (await app.execute(text(f"SELECT count(*) FROM spa.{table}"))).scalar() == 0
    async with env.worker_transaction(TENANT_B) as worker:
        assert list(await worker.execute(text("SELECT * FROM spa.anomaly_evidence_state()"))) == []


async def test_runs_flags_and_decisions_are_insert_only(env: Env) -> None:
    _, _, case_id = await world(env)
    await decide(env, case_id, "BUDGET_HOLDER_QUERY")
    for table in ("anomaly_run", "anomaly_flag", "anomaly_decision"):
        for statement in (f"UPDATE spa.{table} SET tenant_id = tenant_id",
                          f"DELETE FROM spa.{table}"):  # fmt: skip
            with pytest.raises(DBAPIError):
                await env.sql(statement)
    with pytest.raises(DBAPIError):
        await env.sql("DELETE FROM spa.anomaly_case")
    assert len(await env.sql("SELECT 1 FROM spa.anomaly_decision")) == 1


async def test_a_decision_code_outside_d1_is_rejected(env: Env) -> None:
    _, _, case_id = await world(env)
    with pytest.raises(DBAPIError) as caught:
        await decide(env, case_id, "NOT_DUPLICATE")
    assert sqlstate(caught) == "23514"
    await decide(env, case_id, "NO_ISSUE")  # the control commits
    [case] = await env.sql("SELECT status, version FROM spa.anomaly_case WHERE id = :c", c=case_id)
    assert (case.status, case.version) == ("DISMISSED_BY_HUMAN", 2)


@pytest.mark.parametrize(
    "assignment", ["digest = repeat('e', 64)", "head_run_id = gen_random_uuid()", "exposure = 1"]
)
async def test_the_app_cannot_update_case_evidence_columns(env: Env, assignment: str) -> None:
    _, _, case_id = await world(env)
    with pytest.raises(DBAPIError) as caught:
        async with as_app(env) as app:
            await app.execute(
                text(f"UPDATE spa.anomaly_case SET {assignment} WHERE id = :c"), {"c": case_id}
            )
    assert sqlstate(caught) == "42501"


async def test_the_app_cannot_move_a_case_without_a_decision(env: Env) -> None:
    _, _, case_id = await world(env)
    with pytest.raises(DBAPIError):
        async with as_app(env) as app:
            await app.execute(
                text(
                    "UPDATE spa.anomaly_case SET status = 'CONFIRMED_BY_HUMAN', "
                    "version = version + 1 WHERE id = :c"
                ),
                {"c": case_id},
            )


async def test_the_agent_role_has_no_access_to_anomaly_tables(env: Env) -> None:
    await world(env)
    for table in TABLES:
        [grant] = await env.sql(
            f"SELECT has_table_privilege('spa_agent_ro', 'spa.{table}', 'SELECT') AS ok"
        )
        assert not grant.ok
        with pytest.raises(DBAPIError) as caught:
            async with env.worker_transaction() as worker:
                await worker.execute(text("SET LOCAL ROLE spa_agent_ro"))
                await worker.execute(text(f"SELECT 1 FROM spa.{table}"))
        assert sqlstate(caught) == "42501"


async def _supplier(env: Env) -> UUID:
    [found] = await env.sql(
        "SELECT ps.supplier_id FROM spa.payment_supplier ps JOIN spa.payment p "
        "ON p.tenant_id = ps.tenant_id AND p.id = ps.payment_id "
        "WHERE p.tenant_id = :t AND p.amount = 1250.00",
        t=TENANT_A,
    )
    supplier: UUID = found.supplier_id
    return supplier


async def _profile(env: Env, supplier: UUID) -> UUID:
    check = uuid4()
    await env.as_worker(
        "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
        "company_number, company_name, raw_status, previous_names, candidates, incomplete, "
        "response_sha256, restricted_class) VALUES (:t, :id, :s, 'PROFILE', 'FOUND', "
        "'screen-name/1', '01234567', 'ACME WIDGETS LTD', 'active', '{}', '[]', false, "
        "repeat('a', 64), 'STANDARD')",
        t=TENANT_A, id=check, s=supplier,
    )  # fmt: skip
    return check


async def _link(env: Env, supplier: UUID, check: UUID) -> None:
    await env.as_worker(
        "INSERT INTO spa.supplier_company (tenant_id, supplier_id, version, action, method, "
        "company_number, profile_check_id, rule_version, restricted_class) VALUES (:t, :s, 1, "
        "'LINK', 'OPERATOR_CONFIRMED', '01234567', :c, 'screen-name/1', 'STANDARD')",
        t=TENANT_A, s=supplier, c=check,
    )  # fmt: skip


async def _failed_check(env: Env, supplier: UUID) -> None:
    await env.as_worker(
        "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
        "query, candidates, incomplete, restricted_class) VALUES (:t, :id, :s, 'SEARCH', "
        "'CH_UNAVAILABLE', 'screen-name/1', 'Acme', '[]', false, 'STANDARD')",
        t=TENANT_A, id=uuid4(), s=supplier,
    )  # fmt: skip


@pytest.mark.parametrize("change", ["link", "failed_check", "new_version", "dup_seal"])
async def test_evidence_state_is_stale_after_a_new_link_recheck_or_version(
    env: Env, change: str
) -> None:
    manifest = await published(env, SEPTEMBER_LINES)
    supplier = await _supplier(env)
    check = await _profile(env, supplier) if change == "link" else None
    if change == "dup_seal":
        # October changes September's detection scope; its latest seal is still the old run.
        await published(env, [line(7, "Quiet Supplier Ltd", "75.00", "10/10/2026")], OCTOBER)
    run_id = await insert_run(env, manifest)
    assert [(s.run_id, s.state) for s in await states(env)] == [(run_id, "CURRENT")]

    if change == "link":
        assert check is not None
        await _link(env, supplier, check)
    elif change == "failed_check":
        await _failed_check(env, supplier)
    elif change == "new_version":
        await published(env, [line(7, "Quiet Supplier Ltd", "75.00", "10/10/2026")], OCTOBER)
    else:
        await redetect(env)
    assert [(s.run_id, s.state) for s in await states(env)] == [(run_id, "STALE")]

    rerun = await insert_run(env, manifest)  # pinned to everything as it now stands
    assert [(s.run_id, s.state) for s in await states(env)] == [(rerun, "CURRENT")]


async def test_the_decision_trigger_refuses_a_stale_head_run(env: Env) -> None:
    _, _, case_id = await world(env)
    await decide(env, case_id, "BUDGET_HOLDER_QUERY")  # current: the control commits
    await _failed_check(env, await _supplier(env))
    with pytest.raises(DBAPIError) as caught:
        await decide(env, case_id, "NO_ISSUE")
    assert "current evidence" in str(caught.value)
    [case] = await env.sql("SELECT status, version FROM spa.anomaly_case WHERE id = :c", c=case_id)
    assert (case.status, case.version) == ("REVIEW_REQUIRED", 2)


async def test_the_evidence_state_reads_nothing_outside_member_or_service(env: Env) -> None:
    await world(env)
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        await app.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(TENANT_A)}
        )
        assert list(await app.execute(text("SELECT * FROM spa.anomaly_evidence_state()"))) == []
