"""Helpers for SPA-10 integration tests: publish Leeds-format months, detect, build."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

from spa.adapters.councils.leeds import HEADER
from spa.app.cases import CaseBuilder
from spa.app.duplicates import Detector, Outcome, backlog
from spa.app.ingest import Outcome as Staged
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.suppliers import Resolver
from spa.db.cases import PostgresCaseStore
from spa.db.duplicates import PostgresDuplicateStore
from spa.db.suppliers import PostgresSupplierStore
from spa.domain import case_plan as cp
from spa.domain import duplicates as dup
from spa.domain.supplier_names import fingerprint as name_fingerprint
from tests.ingest_fixtures import csv_bytes, row
from tests.integration.db.ingest_env import SEPTEMBER, TENANT_A, Env, download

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
    env: Env, lines: Sequence[list[str]], period: date = SEPTEMBER, tenant: UUID = TENANT_A
) -> UUID:
    """Stage, normalize and resolve one month; return its manifest."""
    result = await env.ingestor(download(csv_bytes(lines))).run(tenant, period)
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
    env: Env, lines: Sequence[list[str]], period: date = SEPTEMBER, tenant: UUID = TENANT_A
) -> UUID:
    """Stage, normalize, resolve and detect one month; return its manifest."""
    manifest = await loaded(env, lines, period, tenant)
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


async def covered_world(env: Env, september: Sequence[list[str]], tenant: UUID = TENANT_A) -> None:
    """Publish August 2026 to January 2027 (September as given), then re-detect them all."""
    for period in COVERED:
        lines = september if period == SEPTEMBER else [
            line(900 + period.month, "Quiet Supplier Ltd", "75.00",
                 f"10/{period.month:02d}/{period.year}")
        ]  # fmt: skip
        await published(env, lines, period, tenant)
    detector = Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint())
    results, _ = await backlog(detector, PostgresDuplicateStore(env.worker), tenant, None, 24)
    assert all(r.ok for r in results), results
