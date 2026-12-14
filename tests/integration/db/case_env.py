"""Helpers for SPA-10 integration tests: publish Leeds-format months, detect, build."""

from collections.abc import Callable, Mapping, Sequence
from datetime import date
from typing import Any
from uuid import UUID, uuid4

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.adapters.councils.leeds import HEADER
from spa.adapters.councils.synthetic import SPEC as SYNTHETIC
from spa.app.cases import CaseBuilder
from spa.app.duplicates import Detector, Outcome, backlog
from spa.app.ingest import Outcome as Staged
from spa.app.ingest import SourceSpec
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.suppliers import Resolver
from spa.db import context
from spa.db.cases import PostgresCaseStore
from spa.db.duplicates import PostgresDuplicateStore
from spa.db.suppliers import PostgresSupplierStore
from spa.domain import case_plan as cp
from spa.domain import duplicates as dup
from spa.domain.supplier_names import fingerprint as name_fingerprint
from tests.ingest_fixtures import csv_bytes, row
from tests.integration.db.ingest_env import DATABASE, SEPTEMBER, TENANT_A, Env, download
from tests.integration.db.support import connect

GATE = Gate(LocalOpenWindow(), RunMode.NORMAL)
_DATE = HEADER.index("Payment Date")
_REF = HEADER.index("Transaction Number")


def line(n: int, name: str, amount: str, day: str, ref: str | None = None) -> list[str]:
    """One synthetic record: beneficiary, amount, payment date (dd/mm/yyyy), reference."""
    r = row(n, amount=amount, beneficiary=name)
    r[_DATE] = day
    r[_REF] = ref if ref is not None else f"T-{n:05d}"
    return r


async def loaded(
    env: Env,
    lines: Sequence[list[str]],
    period: date = SEPTEMBER,
    tenant: UUID = TENANT_A,
    spec: SourceSpec = SYNTHETIC,
) -> UUID:
    """Stage, normalize and resolve one month; return its manifest.

    The records are made up, so by default the manifest says so (the synthetic licence);
    pass the council's own spec to stand for a month it published.
    """
    result = await env.ingestor(download(csv_bytes(lines)), spec=spec).run(tenant, period)
    assert result.outcome is Staged.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    assert (await env.normalizer().run(tenant, result.manifest_id)).ok
    resolver = Resolver(PostgresSupplierStore(env.worker), GATE, name_fingerprint())
    assert (await resolver.run(tenant, result.manifest_id)).ok
    return result.manifest_id


async def detected(env: Env, manifest: UUID, tenant: UUID = TENANT_A) -> None:
    """Detect one loaded month."""
    result = await Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint()).run(
        tenant, manifest
    )
    assert result.outcome in (Outcome.DETECTED, Outcome.ALREADY_DETECTED), result


async def published(
    env: Env,
    lines: Sequence[list[str]],
    period: date = SEPTEMBER,
    tenant: UUID = TENANT_A,
    spec: SourceSpec = SYNTHETIC,
) -> UUID:
    """Stage, normalize, resolve and detect one month; return its manifest."""
    manifest = await loaded(env, lines, period, tenant, spec)
    await detected(env, manifest, tenant)
    return manifest


def builder(env: Env, caps: cp.CaseCaps | None = None) -> CaseBuilder:
    """The real build use case on the worker login."""
    return CaseBuilder(PostgresCaseStore(env.worker), GATE, caps)


async def cases(env: Env) -> list[Any]:
    """Every case with its head revision, oldest first."""
    return await env.sql(
        "SELECT c.id, c.status, c.version, c.revision_no, c.family, c.superseded_by, "
        "c.origin_case_id, v.n, v.m, v.exposure, v.reasons, v.anchor_payment_id, v.digest "
        "FROM spa.review_case c JOIN spa.case_revision v ON v.case_id = c.id "
        "AND v.revision_no = c.revision_no ORDER BY c.created_at, c.id"
    )


COVERED = [date(2026, m, 1) for m in (8, 9, 10, 11, 12)] + [date(2027, 1, 1)]
"""September's members are covered 31 days each way (Leeds: one month before through
four after), so their reversal statuses are complete and a case can reach review."""


async def covered_world(
    env: Env,
    september: Sequence[list[str]],
    tenant: UUID = TENANT_A,
    others: Mapping[date, Sequence[list[str]]] | None = None,
    spec_of: Callable[[date], SourceSpec] = lambda _: SYNTHETIC,
) -> None:
    """Publish August 2026 to January 2027 (September as given), then re-detect them all.

    ``others`` adds records to other months; ``spec_of`` picks each month's source spec
    (synthetic unless a test stands a month in for one a council published).
    """
    for period in COVERED:
        quiet = [line(900 + period.month, "Quiet Supplier Ltd", "75.00",
                      f"10/{period.month:02d}/{period.year}")]  # fmt: skip
        lines = september if period == SEPTEMBER else [*quiet, *(others or {}).get(period, [])]
        await published(env, lines, period, tenant, spec_of(period))
    detector = Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint())
    results, _ = await backlog(detector, PostgresDuplicateStore(env.worker), tenant, None, 24)
    assert all(r.ok for r in results), results


DECIDER_OID = UUID("00000000-0000-4000-8000-00000000d001")
DECIDER_TID = UUID("00000000-0000-4000-8000-00000000d0d0")


async def decide(env: Env, case_id: UUID, decision: str = "NOT_DUPLICATE") -> None:
    """Record a decision directly, as the API role in member context (the database path)."""
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        await decide_in(app, case_id, decision)


async def decide_in(app: AsyncConnection, case_id: UUID, decision: str = "NOT_DUPLICATE") -> None:
    """Record a decision inside the caller's ``spa_app`` transaction (not committed)."""
    status = {"NOT_DUPLICATE": "DISMISSED_BY_HUMAN", "CREDIT_CLEARED": "DISMISSED_BY_HUMAN",
              "DUPLICATE_RECOVERY_REQUESTED": "CONFIRMED_BY_HUMAN",
              "BUDGET_HOLDER_QUERY": "REVIEW_REQUIRED"}[decision]  # fmt: skip
    subject = context.IdentityContext(DECIDER_OID, DECIDER_TID)
    await context.apply(
        app, context.TenantContext(TENANT_A, context.AuthMode.MEMBER, subject=subject)
    )
    [case] = await app.execute(
        text("SELECT version, revision_no FROM spa.review_case WHERE id = :c"), {"c": case_id}
    )
    [state] = await app.execute(text("SELECT build_id FROM spa.case_evidence_state()"))
    decision_id = uuid4()
    await app.execute(
        text(
            "INSERT INTO spa.review_decision (tenant_id, id, case_id, case_version, "
            "revision_no, build_id, decision, actor_directory, actor_oid, actor_pseudonym, "
            "actor_role, label_source, label_kind, rule_fingerprint, idempotency_key, "
            "request_digest, restricted_class) VALUES (:t, :id, :c, :v, :r, :b, :d, :tid, "
            ":oid, :ps, 'assurance_analyst', 'HUMAN_REVIEW', 'WORKFLOW_DISPOSITION', "
            "repeat('a', 64), gen_random_uuid(), repeat('b', 64), 'STANDARD')"
        ),
        {
            "t": TENANT_A,
            "id": decision_id,
            "c": case_id,
            "v": case.version,
            "r": case.revision_no,
            "b": state.build_id,
            "d": decision,
            "tid": DECIDER_TID,
            "oid": DECIDER_OID,
            "ps": "s1:" + "A" * 43,
        },
    )
    await app.execute(
        text(
            "UPDATE spa.review_case SET status = :s, version = version + 1, "
            "last_decision_id = :id, updated_at = clock_timestamp() WHERE id = :c"
        ),
        {"s": status, "id": decision_id, "c": case_id},
    )


async def redetect(env: Env, tenant: UUID = TENANT_A) -> None:
    """Re-detect every month without a current run (what the chained job does)."""
    store = PostgresDuplicateStore(env.worker)
    results, _ = await backlog(Detector(store, GATE, dup.fingerprint()), store, tenant, None, 24)
    assert all(r.ok for r in results), results


THREE = [
    line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
    line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),
    line(3, "Acme Widgets Ltd", "1250.00", "08/09/2026"),
]
TWO_CASES = [*THREE, line(5, "Beta Gadgets Ltd", "900.00", "03/09/2026"),
             line(6, "Beta Gadgets Ltd", "900.00", "06/09/2026")]  # fmt: skip
