"""The anomaly runner over PostgreSQL: runs, flags, cases and evidence currency (SPA-16).

One world: June 2026 to January 2027 published and detected. Acme is paid 100.00 every
fortnight, then 6000.00 in September (an unusual amount); Beta's September credit has no
equal payment in any publication (an unmatched credit). Every other month holds one
quiet payment.
"""

from datetime import date
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from spa.app.anomalies import Outcome
from tests.integration.db.anomaly_env import (
    SEARCH,
    anomaly_cases,
    decide,
    evaluated,
    link,
    profile,
    runner,
    search,
    states,
    supplier_of,
    world,
)
from tests.integration.db.ingest_env import (
    AUGUST,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import require_database

require_database()
pytestmark = pytest.mark.integration


async def runs(env: Env) -> int:
    return len(await env.sql("SELECT 1 FROM spa.anomaly_run"))


async def test_a_run_writes_flags_cases_and_eligible_counts(env: Env) -> None:
    run_id = await evaluated(env, (await world(env))[SEPTEMBER])
    [run] = await env.sql("SELECT counts, slots FROM spa.anomaly_run WHERE id = :r", r=run_id)
    counts = run.counts
    assert (counts["source_rows"], counts["resolved_rows"], counts["date_covered_rows"]) == (
        2, 2, 2,
    )  # fmt: skip
    assert counts["UNUSUAL_AMOUNT.FLAGGED"] == counts["UNMATCHED_CREDIT.FLAGGED"] == 1
    assert counts["POST_DISSOLUTION.GAP.COMPANY_NOT_LINKED"] == 1
    assert counts["flags"] == 2
    flags = await env.sql("SELECT kind FROM spa.anomaly_flag ORDER BY kind")
    assert [f.kind for f in flags] == ["UNMATCHED_CREDIT", "UNUSUAL_AMOUNT"]
    found = [(c.amount, c.status, c.version, c.kinds) for c in await anomaly_cases(env)]
    assert [(str(a), s, v, k) for a, s, v, k in found] == [
        ("-300.00", "REVIEW_REQUIRED", 1, ["UNMATCHED_CREDIT"]),
        ("6000.00", "REVIEW_REQUIRED", 1, ["UNUSUAL_AMOUNT"]),
    ]
    assert [(s.run_id, s.state) for s in await states(env)] == [(run_id, "CURRENT")]


async def test_a_rerun_with_the_same_pins_writes_nothing(env: Env) -> None:
    september = (await world(env))[SEPTEMBER]
    run_id = await evaluated(env, september)
    again = await runner(env).run(TENANT_A, september)
    assert (again.outcome, again.run_id) == (Outcome.ALREADY_CURRENT, run_id)
    assert await runs(env) == 1


async def test_a_search_only_check_stales_the_run_and_one_rerun_replaces_it(env: Env) -> None:
    september = (await world(env))[SEPTEMBER]
    first = await evaluated(env, september)
    before = await anomaly_cases(env)
    await search(env, await supplier_of(env, "Acme Widgets Ltd"))
    assert [(s.run_id, s.state) for s in await states(env)] == [(first, "STALE")]
    with pytest.raises(DBAPIError) as caught:
        await decide(env, before[1].id, "NO_ISSUE")
    assert "current evidence" in str(caught.value)

    second = await evaluated(env, september)
    assert [(s.run_id, s.state) for s in await states(env)] == [(second, "CURRENT")]
    after = await anomaly_cases(env)
    assert [(c.id, c.version, c.digest) for c in after] == [
        (c.id, c.version, c.digest) for c in before
    ]
    assert {c.head_run_id for c in after} == {second}
    again = await runner(env).run(TENANT_A, september)
    assert (again.outcome, again.run_id) == (Outcome.ALREADY_CURRENT, second)
    assert await runs(env) == 2


async def test_a_check_stamped_before_the_run_but_committed_after_it_stales_the_run(
    env: Env,
) -> None:
    # Company rows are stamped when inserted, not when committed: a later stamp committed
    # first must not hide an earlier one that commits after the run.
    september = (await world(env))[SEPTEMBER]
    acme = await supplier_of(env, "Acme Widgets Ltd")
    async with env.worker_transaction() as late:
        await late.execute(text(SEARCH), {"t": TENANT_A, "id": uuid4(), "s": acme})
        await search(env, acme)
        first = await evaluated(env, september)
        assert [(s.run_id, s.state) for s in await states(env)] == [(first, "CURRENT")]
    assert [(s.run_id, s.state) for s in await states(env)] == [(first, "STALE")]


async def test_unchanged_evidence_moves_the_head_run_and_keeps_the_version(env: Env) -> None:
    september = (await world(env))[SEPTEMBER]
    await evaluated(env, september)
    before = await anomaly_cases(env)
    # A link for a supplier with nothing in September changes the tenant's company pins.
    quiet = await supplier_of(env, "Quiet Supplier Ltd")
    await link(env, quiet, await profile(env, quiet))
    second = await evaluated(env, september)
    after = await anomaly_cases(env)
    assert [(c.id, c.status, c.version, c.digest) for c in after] == [
        (c.id, c.status, c.version, c.digest) for c in before
    ]
    assert {c.head_run_id for c in after} == {second}


async def test_changed_evidence_reopens_a_decided_case_and_keeps_its_decision(env: Env) -> None:
    september = (await world(env))[SEPTEMBER]
    await evaluated(env, september)
    acme = (await anomaly_cases(env))[1]
    await decide(env, acme.id, "NO_ISSUE")
    # The company was dissolved before the September payment.
    supplier = await supplier_of(env, "Acme Widgets Ltd")
    await link(env, supplier, await profile(env, supplier, "dissolved", date(2026, 9, 1)))
    second = await evaluated(env, september)
    [case] = [c for c in await anomaly_cases(env) if c.id == acme.id]
    assert (case.status, case.version, case.head_run_id) == ("REVIEW_REQUIRED", 3, second)
    assert sorted(case.kinds) == ["POST_DISSOLUTION", "UNUSUAL_AMOUNT"]
    assert case.digest != acme.digest
    decisions = await env.sql("SELECT decision, case_version FROM spa.anomaly_decision")
    assert [(d.decision, d.case_version) for d in decisions] == [("NO_ISSUE", 1)]
    [flag] = await env.sql(
        "SELECT exposure FROM spa.anomaly_flag WHERE run_id = :r AND kind = 'POST_DISSOLUTION'",
        r=second,
    )
    assert str(flag.exposure) == "6000.00"


async def test_august_processing_leaves_september_cases_untouched(env: Env) -> None:
    manifests = await world(env)
    await evaluated(env, manifests[SEPTEMBER])
    before = await anomaly_cases(env)
    await evaluated(env, manifests[AUGUST])
    assert await anomaly_cases(env) == before
    current = {(s.period, s.state) for s in await states(env)}
    assert current == {(AUGUST, "CURRENT"), (SEPTEMBER, "CURRENT")}


async def test_two_tenants_never_see_each_others_runs(env: Env) -> None:
    september = (await world(env))[SEPTEMBER]
    await evaluated(env, september)
    assert (await runner(env).run(TENANT_B, september)).outcome is Outcome.NOT_FOUND
    assert await states(env, TENANT_B) == []
    async with env.worker_transaction(TENANT_B) as worker:
        for table in ("anomaly_run", "anomaly_flag", "anomaly_case"):
            found = await worker.execute(text(f"SELECT count(*) FROM spa.{table}"))
            assert found.scalar() == 0
