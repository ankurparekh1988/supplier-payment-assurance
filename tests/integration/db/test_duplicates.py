"""Duplicate detection against real PostgreSQL, as the real worker login (SPA-09)."""

from collections.abc import Sequence
from datetime import date
from typing import Any
from uuid import UUID

import pytest

from spa.adapters.councils.leeds import HEADER
from spa.app.duplicates import Detector, Outcome
from spa.app.ingest import Outcome as Staged
from spa.app.lifecycle import Gate, LocalOpenWindow, RunMode
from spa.app.suppliers import Resolver
from spa.db.duplicates import PostgresDuplicateStore
from spa.db.suppliers import PostgresSupplierStore
from spa.domain import duplicates as dup
from spa.domain.supplier_names import fingerprint as name_fingerprint
from tests.ingest_fixtures import csv_bytes, row
from tests.integration.db.ingest_env import (
    SEPTEMBER,
    TENANT_A,
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import require_database

require_database()
pytestmark = pytest.mark.integration

GATE = Gate(LocalOpenWindow(), RunMode.NORMAL)
_DATE = HEADER.index("Payment Date")
_REF = HEADER.index("Transaction Number")


def line(n: int, name: str, amount: str, day: str, ref: str | None = None) -> list[str]:
    """One synthetic record: beneficiary, amount, payment date (dd/mm/yyyy), reference."""
    r = row(n, amount=amount, beneficiary=name)
    r[_DATE] = day
    r[_REF] = ref if ref is not None else f"T-{n:05d}"
    return r


async def published_month(
    env: Env, lines: Sequence[list[str]], period: date = SEPTEMBER, tenant: UUID = TENANT_A
) -> UUID:
    """Stage, normalize and resolve one month."""
    result = await env.ingestor(download(csv_bytes(lines))).run(tenant, period)
    assert result.outcome is Staged.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    assert (await env.normalizer().run(tenant, result.manifest_id)).ok
    resolver = Resolver(PostgresSupplierStore(env.worker), GATE, name_fingerprint())
    assert (await resolver.run(tenant, result.manifest_id)).ok
    return result.manifest_id


def detector(env: Env, caps: dup.Caps | None = None) -> Detector:
    return Detector(PostgresDuplicateStore(env.worker), GATE, dup.fingerprint(), caps)


async def flags(env: Env, run: UUID) -> list[Any]:
    return await env.sql(
        "SELECT rule, day_gap, amount, reversal_status, disposition, severity, gap_boundary "
        "FROM spa.duplicate_flag WHERE run_id = :r ORDER BY rule, day_gap",
        r=run,
    )


async def test_a_month_publishes_one_sealed_run_with_its_candidates_and_one_audit(
    env: Env,
) -> None:
    manifest = await published_month(
        env,
        [
            line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
            line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),  # rule 3, 3 days
            line(3, "Acme Widgetz Ltd", "800.00", "06/09/2026"),
            line(4, "Acme Widgets Ltd", "800.00", "09/09/2026"),  # rule 4, near alias
            line(5, "Small Things Ltd", "120.00", "03/09/2026"),
            line(6, "Small Things Ltd", "120.00", "03/09/2026"),  # under the floor
        ],
    )
    result = await detector(env).run(TENANT_A, manifest)
    assert result.outcome is Outcome.DETECTED, result
    assert result.run_id is not None
    assert result.complete is False  # neighbouring months are absent
    got = [tuple(f) for f in await flags(env, result.run_id)]
    assert [(g[0], g[1]) for g in got] == [
        ("NEAR_ALIAS_WINDOW", 3),
        ("SAME_SUPPLIER_WINDOW", 3),
    ]
    [run] = await env.sql(
        "SELECT slots, gap_slots, flags, below_floor_pairs, below_floor_amount "
        "FROM spa.duplicate_run WHERE id = :r",
        r=result.run_id,
    )
    assert run.slots == len(dup.scope(dup.POLICIES["leeds-spending"], SEPTEMBER))
    assert (run.flags, run.below_floor_pairs, str(run.below_floor_amount)) == (2, 1, "120.00")
    audits = await env.sql(
        "SELECT action FROM spa.audit_event WHERE object_id = :r", r=result.run_id
    )
    assert [a.action for a in audits] == ["duplicate.detected"]
    again = await detector(env).run(TENANT_A, manifest)
    assert (again.outcome, again.run_id) == (Outcome.ALREADY_DETECTED, result.run_id)
    current = await env.sql(
        "SELECT run_id FROM spa.duplicate_current_run WHERE manifest_id = :m", m=manifest
    )
    assert [c.run_id for c in current] == [result.run_id]
