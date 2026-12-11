"""A campaign tenant whose history isn't all synthetic is refused before any write (SPA-12)."""

import pytest

from spa import jobs
from spa.adapters.councils.synthetic import month_rows
from spa.app.ingest import Outcome as Staged
from tests.ingest_fixtures import csv_bytes
from tests.integration.db.case_env import GATE
from tests.integration.db.ingest_env import (
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import require_database

require_database()
pytestmark = pytest.mark.integration

_SCALED = {"records": 600, "pairs": 4, "boundary": 3}


async def test_a_campaign_tenant_with_council_history_is_refused_before_any_write(
    env: Env, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(jobs, "_LEEDS", _SCALED)
    a, b = jobs.CAMPAIGN_TENANTS
    for tenant in (a, b):
        await env.sql("INSERT INTO spa.tenant (id, status) VALUES (:t, 'ACTIVE')", t=tenant)
    # A council month staged in the first tenant (as if before the boundary existed).
    feb = jobs.CAMPAIGN_MONTHS[0]
    council = await env.ingestor(download(csv_bytes(month_rows(feb, 50, 0, 0)))).run(a, feb)
    assert council.outcome is Staged.STAGED_NEW_VERSION
    caplog.set_level("INFO", logger="spa.jobs")
    assert await jobs.campaign(env.worker, GATE) == 1
    assert f"campaign.refused tenant={a} reason=not_synthetic_history" in caplog.text
    # Nothing written for it: the council month is still only staged, and no payment exists.
    [(verified,)] = await env.sql(
        "SELECT verified_at IS NOT NULL FROM spa.source_manifest WHERE id = :m",
        m=council.manifest_id,
    )
    [(payments,)] = await env.sql("SELECT count(*) FROM spa.payment WHERE tenant_id = :t", t=a)
    assert (verified, payments) == (False, 0)
    # The other tenant still ran and proved itself.
    assert f"campaign.readback tenant={b} ok=true" in caplog.text
