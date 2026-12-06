"""Helpers for SPA-10 integration tests: publish Leeds-format months, detect, build."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

from spa.adapters.councils.leeds import HEADER
from spa.app.cases import CaseBuilder
from spa.app.duplicates import Detector, Outcome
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


async def published(
    env: Env, lines: Sequence[list[str]], period: date = SEPTEMBER, tenant: UUID = TENANT_A
) -> UUID:
    """Stage, normalize, resolve and detect one month; return its manifest."""
    result = await env.ingestor(download(csv_bytes(lines))).run(tenant, period)
    assert result.outcome is Staged.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    assert (await env.normalizer().run(tenant, result.manifest_id)).ok
    resolver = Resolver(PostgresSupplierStore(env.worker), GATE, name_fingerprint())
    assert (await resolver.run(tenant, result.manifest_id)).ok
    detected = await Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint()).run(
        tenant, result.manifest_id
    )
    assert detected.outcome in (Outcome.DETECTED, Outcome.ALREADY_DETECTED), detected
    return result.manifest_id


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
