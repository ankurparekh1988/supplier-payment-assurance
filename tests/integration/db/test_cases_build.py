"""The case build against real PostgreSQL, as the real worker login (SPA-10)."""

import pytest

from spa.app.cases import BuildOutcome
from tests.integration.db.case_env import builder, cases, covered_world, line, published
from tests.integration.db.ingest_env import (
    TENANT_A,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import require_database

require_database()
pytestmark = pytest.mark.integration

THREE_COPIES = [
    line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
    line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),
    line(3, "Acme Widgets Ltd", "1250.00", "08/09/2026"),
]


async def test_a_first_build_seals_one_case_with_its_projection_and_audits(env: Env) -> None:
    await published(env, THREE_COPIES)
    result = await builder(env).run(TENANT_A)
    assert result.outcome is BuildOutcome.SEALED, result
    [case] = await cases(env)
    assert (case.n, case.m, str(case.exposure), case.family) == (3, 0, "2500.00", "SAME_SUPPLIER")
    # One month alone: the neighbours' coverage is missing, so the case can't be decided.
    assert case.status == "INCOMPLETE" and "CREDIT_UNRESOLVED" in case.reasons
    [projection] = await env.sql(
        "SELECT case_id, revision_no FROM spa.case_build_case WHERE build_id = :b",
        b=result.build_id,
    )
    assert (projection.case_id, projection.revision_no) == (case.id, 1)
    audits = await env.sql(
        "SELECT action FROM spa.audit_event WHERE object_id IN (:b, :c) ORDER BY occurred_at",
        b=result.build_id, c=case.id,
    )  # fmt: skip
    assert [a.action for a in audits] == ["case.created", "case.build_sealed"]
    again = await builder(env).run(TENANT_A)
    assert again.outcome is BuildOutcome.ALREADY_BUILT
    assert len(await cases(env)) == 1


async def test_covered_evidence_reaches_review_and_reruns_change_nothing(env: Env) -> None:
    await covered_world(env, THREE_COPIES)
    result = await builder(env).run(TENANT_A)
    assert result.outcome is BuildOutcome.SEALED, result
    [case] = await cases(env)
    assert (case.status, list(case.reasons), str(case.exposure)) == (
        "REVIEW_REQUIRED",
        [],
        "2500.00",
    )
    [state] = await env.sql(
        "SELECT generation, aggregate, components, gap_targets FROM spa.case_build b "
        "JOIN spa.case_build_seal s ON s.build_id = b.id WHERE b.id = :b",
        b=result.build_id,
    )
    assert (str(state.aggregate), state.components, state.gap_targets) == ("2500.00", 1, 0)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.ALREADY_BUILT
