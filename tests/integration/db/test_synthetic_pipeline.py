"""Synthetic months run the real pipeline: exactly the planted pairs are flagged (SPA-12)."""

from datetime import date
from uuid import UUID

import pytest

from spa import jobs
from spa.adapters.councils.synthetic import INSTRUCTION_LABEL, SyntheticSource
from spa.app.ingest import Ingestor
from spa.app.ingest import Outcome as Staged
from spa.app.suppliers import Resolver
from spa.db.suppliers import PostgresSupplierStore
from spa.domain.supplier_names import fingerprint as name_fingerprint
from tests.integration.db.case_env import GATE, detected
from tests.integration.db.ingest_env import (
    TENANT_A,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import require_database

require_database()
pytestmark = pytest.mark.integration

SEPTEMBER, OCTOBER = date(2026, 9, 1), date(2026, 10, 1)
SOURCE = SyntheticSource(records=600, pairs=4, boundary=3)


async def _run(env: Env, period: date) -> UUID:
    result = await Ingestor(SOURCE, env.store(), GATE).run(TENANT_A, period)
    assert result.outcome is Staged.STAGED_NEW_VERSION, result
    assert result.manifest_id is not None
    assert (await env.normalizer().run(TENANT_A, result.manifest_id)).ok
    resolver = Resolver(PostgresSupplierStore(env.worker), GATE, name_fingerprint())
    assert (await resolver.run(TENANT_A, result.manifest_id)).ok
    await detected(env, result.manifest_id)
    return result.manifest_id


async def _flags(env: Env, manifest: UUID) -> list[str]:
    found = await env.sql(
        "SELECT f.rule FROM spa.duplicate_flag f JOIN spa.payment l "
        "ON l.tenant_id = f.tenant_id AND l.id = f.later_payment_id WHERE l.manifest_id = :m",
        m=manifest,
    )
    return [row.rule for row in found]


async def test_two_synthetic_months_flag_exactly_the_planted_pairs(env: Env) -> None:
    september = await _run(env, SEPTEMBER)
    october = await _run(env, OCTOBER)
    # Within each month: the planted pairs; October also pairs with September's 28th.
    assert await _flags(env, september) == ["SAME_SUPPLIER_WINDOW"] * 4
    assert await _flags(env, october) == ["SAME_SUPPLIER_WINDOW"] * (4 + 3)
    for manifest in (september, october):
        [(payments,)] = await env.sql(
            "SELECT count(*) FROM spa.payment WHERE manifest_id = :m", m=manifest
        )
        [(rejected,)] = await env.sql(
            "SELECT count(*) FROM spa.payment_rejection WHERE manifest_id = :m", m=manifest
        )
        assert (payments, rejected) == (600, 0)
    [(adapter, licence)] = await env.sql(
        "SELECT adapter_version, licence FROM spa.source_manifest WHERE id = :m", m=october
    )
    assert (adapter, licence) == ("leeds-synthetic/1", "synthetic")


_SCALED = {"records": 600, "pairs": 4, "boundary": 3}


async def _crossing(env: Env) -> int:
    [(crossing,)] = await env.sql(
        "SELECT count(*) FROM spa.duplicate_flag f JOIN spa.payment p "
        "ON p.id IN (f.earlier_payment_id, f.later_payment_id) WHERE p.tenant_id <> f.tenant_id"
    )
    return int(crossing)


async def test_an_interrupted_campaign_resumes_proves_itself_and_repeats(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # The hosted run's sequence as the real worker, with its Leeds-size months scaled down.
    monkeypatch.setattr(jobs, "_LEEDS", _SCALED)
    a, b = jobs.CAMPAIGN_TENANTS
    for tenant in (a, b):
        await env.sql("INSERT INTO spa.tenant (id, status) VALUES (:t, 'ACTIVE')", t=tenant)
    # Interrupted after staging: February is staged, never normalized.
    feb = jobs.CAMPAIGN_MONTHS[0]
    small = SyntheticSource(*(jobs._SMALL[size] for size in ("records", "pairs", "boundary")))
    staged = await Ingestor(small, env.store(), GATE).run(a, feb)
    assert staged.outcome is Staged.STAGED_NEW_VERSION
    caplog.set_level("INFO", logger="spa.jobs")
    assert await jobs.campaign(env.worker, GATE) == 0
    assert "campaign.resume" in caplog.text
    # M2: both overlapping months published at once, with shared periods, under 2 s.
    m2 = [r.getMessage() for r in caplog.records if r.getMessage().startswith("campaign.m2.result")]
    assert len(m2) == 2 and all("established=true overlapped=true" in line for line in m2), m2
    held = [float(line.split("max_lock_hold_s=")[1].split()[0]) for line in m2]
    assert all(0 < hold < jobs.M2_LOCK_LIMIT for hold in held)
    assert caplog.text.count("campaign.readback") == 2 and "ok=false" not in caplog.text
    assert await _crossing(env) == 0
    # A repeat reuses everything: it still proves itself, but publishes nothing for M2.
    caplog.clear()
    assert await jobs.campaign(env.worker, GATE) == 0
    assert "ok=false" not in caplog.text and "established=false" in caplog.text
    for tenant, sized, labelled in ((a, _SCALED, True), (b, jobs._SMALL, False)):
        _, pairs = jobs.expected(sized, labelled)
        [(found,)] = await env.sql(
            "SELECT count(*) FROM (SELECT DISTINCT earlier_payment_id, later_payment_id "
            "FROM spa.duplicate_flag WHERE tenant_id = :t) p",
            t=tenant,
        )
        assert found == pairs
        statuses = dict(
            await env.sql(
                "SELECT status, count(*) FROM spa.review_case WHERE tenant_id = :t GROUP BY status",
                t=tenant,
            )
        )
        assert statuses.get("REVIEW_REQUIRED", 0) > 0, statuses  # covered months are decidable


_CASES = (
    "SELECT c.tenant_id, c.id, c.revision_no, c.status, c.superseded_by, r.digest, r.reasons "
    "FROM spa.review_case c JOIN spa.case_revision r ON r.tenant_id = c.tenant_id "
    "AND r.case_id = c.id AND r.revision_no = c.revision_no ORDER BY c.tenant_id, c.id"
)
_FLAGS = (
    "SELECT tenant_id, earlier_payment_id, later_payment_id, rule, reversal_status "
    "FROM spa.duplicate_flag ORDER BY 1, 2, 3, 4"
)


async def test_the_labelled_month_adds_one_case_and_changes_no_other(
    env: Env, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A stored campaign from before the labelled month, then the rerun that adds it.
    monkeypatch.setattr(jobs, "_LEEDS", _SCALED)
    for tenant in jobs.CAMPAIGN_TENANTS:
        await env.sql(
            "INSERT INTO spa.tenant (id, status) VALUES (:t, 'ACTIVE') ON CONFLICT DO NOTHING",
            t=tenant,
        )
    monkeypatch.setattr(jobs, "LABELLED", (False, False))
    assert await jobs.campaign(env.worker, GATE) == 0
    cases, flags = await env.sql(_CASES), await env.sql(_FLAGS)
    monkeypatch.setattr(jobs, "LABELLED", (True, False))
    assert await jobs.campaign(env.worker, GATE) == 0
    after = await env.sql(_CASES)
    assert [c for c in after if c in cases] == cases  # every case, revision and digest kept
    [new] = [c for c in after if c not in cases]
    first = jobs.CAMPAIGN_TENANTS[0]
    assert (new.tenant_id, new.revision_no, new.status) == (first, 1, "INCOMPLETE")
    assert set(flags) <= set(await env.sql(_FLAGS))
    [(names,)] = await env.sql(
        "SELECT array_agg(DISTINCT p.supplier_name) FROM spa.case_payment m JOIN spa.payment p "
        "ON p.tenant_id = m.tenant_id AND p.id = m.payment_id WHERE m.case_id = :c",
        c=new.id,
    )
    assert names == [INSTRUCTION_LABEL]
