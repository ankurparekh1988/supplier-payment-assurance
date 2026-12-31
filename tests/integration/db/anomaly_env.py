"""Helpers for SPA-16 integration tests: the real runner, decisions and company rows."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.anomalies import AnomalyRunner
from spa.db import context
from spa.db.anomalies import PostgresAnomalyStore
from spa.domain import anomalies as anom
from tests.integration.db.case_env import DECIDER_OID, DECIDER_TID, GATE
from tests.integration.db.ingest_env import DATABASE, TENANT_A, Env
from tests.integration.db.support import connect


def runner(env: Env) -> AnomalyRunner:
    """The real anomaly use case on the worker login."""
    return AnomalyRunner(PostgresAnomalyStore(env.worker), GATE)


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


async def states(env: Env, tenant: UUID = TENANT_A) -> list[Any]:
    """Every target's latest run and whether its evidence is current."""
    async with env.worker_transaction(tenant) as worker:
        found = await worker.execute(text("SELECT * FROM spa.anomaly_evidence_state()"))
        return list(found)


async def supplier_of(env: Env, name: str, tenant: UUID = TENANT_A) -> UUID:
    """The supplier a published spelling resolved to."""
    [found] = await env.sql(
        "SELECT DISTINCT s.id FROM spa.supplier s JOIN spa.supplier_alias a "
        "ON a.tenant_id = s.tenant_id AND a.name_key = s.origin_key "
        "AND a.rule_version = s.origin_rule_version WHERE s.tenant_id = :t AND a.exact_name = :n",
        t=tenant, n=name,
    )  # fmt: skip
    supplier: UUID = found.id
    return supplier


async def profile(
    env: Env, supplier: UUID, status: str = "active", dissolved_on: date | None = None
) -> UUID:
    """Record a found company profile for the supplier; return the check."""
    check = uuid4()
    await env.as_worker(
        "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
        "company_number, company_name, raw_status, previous_names, incorporated_on, "
        "dissolved_on, candidates, incomplete, response_sha256, restricted_class) VALUES (:t, "
        ":id, :s, 'PROFILE', 'FOUND', 'screen-name/1', '01234567', 'ACME WIDGETS LTD', :st, "
        "'{}', DATE '2010-01-01', :d, '[]', false, repeat('a', 64), 'STANDARD')",
        t=TENANT_A, id=check, s=supplier, st=status, d=dissolved_on,
    )  # fmt: skip
    return check


async def link(env: Env, supplier: UUID, check: UUID) -> None:
    """Link the supplier to the profile's company, as an operator would."""
    await env.as_worker(
        "INSERT INTO spa.supplier_company (tenant_id, supplier_id, version, action, method, "
        "company_number, profile_check_id, rule_version, restricted_class) VALUES (:t, :s, 1, "
        "'LINK', 'OPERATOR_CONFIRMED', '01234567', :c, 'screen-name/1', 'STANDARD')",
        t=TENANT_A, s=supplier, c=check,
    )  # fmt: skip


async def search(env: Env, supplier: UUID) -> None:
    """Record a SEARCH-only check that found nothing: no link, no profile."""
    await env.as_worker(
        "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, rule_version, "
        "query, candidates, incomplete, restricted_class) VALUES (:t, :id, :s, 'SEARCH', "
        "'NOT_FOUND', 'screen-name/1', 'Acme', '[]', false, 'STANDARD')",
        t=TENANT_A, id=uuid4(), s=supplier,
    )  # fmt: skip


async def anomaly_cases(env: Env) -> list[Any]:
    """Every anomaly case, by payment amount."""
    return await env.sql(
        "SELECT c.id, c.status, c.version, c.head_run_id, c.digest, c.kinds, p.amount "
        "FROM spa.anomaly_case c JOIN spa.payment p ON p.tenant_id = c.tenant_id "
        "AND p.id = c.payment_id ORDER BY p.amount"
    )
