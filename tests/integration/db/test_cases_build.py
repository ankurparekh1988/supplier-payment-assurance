"""The case build against real PostgreSQL, as the real worker login (SPA-10)."""

from datetime import date
from uuid import UUID

import pytest

from spa.app.cases import BuildOutcome, BuildStart, CaseBuilder
from spa.app.duplicates import Detector, backlog
from spa.db.cases import PostgresCaseStore
from spa.db.duplicates import PostgresDuplicateStore
from spa.domain import case_plan as cp
from spa.domain import duplicates as dup
from tests.ingest_fixtures import csv_bytes
from tests.integration.db.case_env import (
    GATE,
    builder,
    cases,
    covered_world,
    decide,
    decide_in,
    detected,
    line,
    loaded,
    published,
    redetect,
)
from tests.integration.db.ingest_env import (
    TENANT_A,
    Env,
    download,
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


# --- Lineage and recovery against the real schema (R88-02, R88-05, R89-01, R89-02) ---


OCTOBER, NOVEMBER = date(2026, 10, 1), date(2026, 11, 1)


async def links(env: Env) -> list[tuple[UUID, UUID]]:
    rows = await env.sql("SELECT case_id, related_case_id FROM spa.case_link")
    return [(r.case_id, r.related_case_id) for r in rows]


async def test_a_later_copy_continues_the_same_case_with_a_new_revision(env: Env) -> None:
    await published(env, THREE_COPIES[:2])
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    [before] = await cases(env)
    # A copy published in October joins September's pair through its unchanged ids.
    await published(env, [line(1, "Acme Widgets Ltd", "1250.00", "10/09/2026")], OCTOBER)
    await redetect(env)  # September's run went stale when October arrived
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    [after] = await cases(env)
    assert (after.id, after.revision_no, after.n) == (before.id, 2, 3)
    assert str(after.exposure) == "2500.00"


async def test_rediscovery_with_new_run_ids_writes_no_revision_and_keeps_citations(
    env: Env,
) -> None:
    september = await published(env, THREE_COPIES)
    first = await builder(env).run(TENANT_A)
    cited = await env.sql("SELECT DISTINCT run_id FROM spa.case_flag")
    # A neighbouring month arrives; September is re-detected under a new run id.
    await published(env, [line(1, "Quiet Supplier Ltd", "75.00", "10/10/2026")], OCTOBER)
    await detected(env, september)
    runs = await env.sql("SELECT id FROM spa.duplicate_run WHERE period = '2026-09-01'")
    assert len(runs) == 2
    second = await builder(env).run(TENANT_A)
    assert second.outcome is BuildOutcome.SEALED and second.counts["revisions"] == 0
    [case] = await cases(env)
    assert case.revision_no == 1
    assert await env.sql("SELECT DISTINCT run_id FROM spa.case_flag") == cited
    [projection] = await env.sql(
        "SELECT case_id, revision_no FROM spa.case_build_case WHERE build_id = :b",
        b=second.build_id,
    )
    assert (projection.case_id, projection.revision_no) == (case.id, 1)
    assert first.build_id != second.build_id


async def test_a_decided_case_never_changes_and_new_evidence_opens_a_linked_case(
    env: Env,
) -> None:
    await covered_world(env, THREE_COPIES)
    first = await builder(env).run(TENANT_A)
    [case] = await cases(env)
    await decide(env, case.id, "DUPLICATE_RECOVERY_REQUESTED")
    # A fourth copy, published with October's next version, changes the evidence.
    october = await loaded(
        env,
        [line(901, "Quiet Supplier Ltd", "75.00", "10/10/2026"),
         line(902, "Acme Widgets Ltd", "1250.00", "11/09/2026")],
        OCTOBER,
    )  # fmt: skip
    assert october is not None
    store = PostgresDuplicateStore(env.worker)
    await backlog(Detector(store, GATE, dup.fingerprint()), store, TENANT_A, None, 24)
    second = await builder(env).run(TENANT_A)
    assert second.outcome is BuildOutcome.SEALED, second
    rows = await cases(env)
    decided = next(r for r in rows if r.id == case.id)
    follow_up = next(r for r in rows if r.id != case.id)
    assert (decided.status, decided.revision_no) == ("CONFIRMED_BY_HUMAN", 1)
    assert (follow_up.status, follow_up.n) == ("REVIEW_REQUIRED", 4)
    assert await links(env) == [(follow_up.id, case.id)]
    current = await env.sql(
        "SELECT case_id FROM spa.case_build_case WHERE build_id = :b", b=second.build_id
    )
    assert [c.case_id for c in current] == [follow_up.id]  # the decision is history now
    assert first.build_id != second.build_id


async def test_an_open_case_whose_evidence_disappears_is_superseded(env: Env) -> None:
    await published(env, THREE_COPIES)
    await builder(env).run(TENANT_A)
    [case] = await cases(env)
    await published(env, [line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026")])  # republished
    result = await builder(env).run(TENANT_A)
    assert result.outcome is BuildOutcome.SEALED and result.counts["supersessions"] == 1
    [gone] = [r for r in await cases(env) if r.id == case.id]
    assert (gone.status, gone.superseded_by) == ("SUPERSEDED", None)


async def test_two_open_cases_merge_and_the_later_one_is_absorbed(env: Env) -> None:
    await published(env, THREE_COPIES[:2])  # A, B: 2 and 5 September
    await published(
        env,
        [line(1, "Acme Widgets Ltd", "1250.00", "01/10/2026"),
         line(2, "Acme Widgets Ltd", "1250.00", "04/10/2026")],
        OCTOBER,
    )  # fmt: skip
    await redetect(env)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    first, second = await cases(env)
    # A payment dated 18 September, published with November, bridges the two components.
    await published(env, [line(1, "Acme Widgets Ltd", "1250.00", "18/09/2026")], NOVEMBER)
    await redetect(env)
    result = await builder(env).run(TENANT_A)
    assert result.outcome is BuildOutcome.SEALED, result
    rows = {r.id: r for r in await cases(env)}
    assert rows[first.id].status in ("REVIEW_REQUIRED", "INCOMPLETE")
    assert rows[first.id].n == 5
    assert (rows[second.id].status, rows[second.id].superseded_by) == ("SUPERSEDED", first.id)


async def test_a_gap_month_makes_the_case_incomplete_and_the_aggregate_partial(
    env: Env,
) -> None:
    await covered_world(env, THREE_COPIES)
    # December's next version arrives but stays unverified: PENDING, inside September's scope.
    staged = await env.ingestor(
        download(csv_bytes([line(1, "Late Ltd", "10.00", "03/12/2026")]))
    ).run(TENANT_A, date(2026, 12, 1))
    assert staged.manifest_id is not None
    await redetect(env)  # the neighbours re-detect with February as a gap slot
    result = await builder(env).run(TENANT_A)
    [case] = await cases(env)
    assert case.status == "INCOMPLETE" and "GAP_TARGET" in case.reasons
    [seal] = await env.sql(
        "SELECT gap_targets, incomplete_components FROM spa.case_build_seal WHERE build_id = :b",
        b=result.build_id,
    )
    assert (seal.gap_targets, seal.incomplete_components) == (1, 1)


async def expire_all(env: Env) -> None:
    """Move every build's start past its deadline (the immutability trigger bypassed)."""
    from sqlalchemy import text

    from tests.integration.db.ingest_env import DATABASE
    from tests.integration.db.support import connect

    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(
            text("UPDATE spa.case_build SET started_at = started_at - interval '1 hour'")
        )


class StopAfter(PostgresCaseStore):
    """Real batches, with a step run after one commits (a concurrent change, or a crash)."""

    def __init__(self, env: Env, after: int, step: object) -> None:
        super().__init__(env.worker)
        self.after, self.step = after, step

    async def publish(self, tenant_id: UUID, build_id: UUID, batch: cp.PlannedBatch) -> None:
        await super().publish(tenant_id, build_id, batch)
        if batch.batch_no == self.after:
            await self.step()  # type: ignore[operator]


TWO_PAIRS = [
    *THREE_COPIES[:2],
    line(5, "Beta Gadgets Ltd", "900.00", "03/09/2026"),
    line(6, "Beta Gadgets Ltd", "900.00", "06/09/2026"),
]


async def test_a_source_change_between_batches_stops_the_build_unsealed(env: Env) -> None:
    await published(env, TWO_PAIRS)

    async def october_arrives() -> None:
        await loaded(env, [line(1, "Late Ltd", "10.00", "03/10/2026")], OCTOBER)

    store = StopAfter(env, 1, october_arrives)
    result = await CaseBuilder(store, GATE, cp.CaseCaps(batch_cases=1)).run(TENANT_A)
    assert result.outcome is BuildOutcome.SOURCE_CHANGED
    assert await env.sql("SELECT 1 FROM spa.case_build_seal") == []


async def test_an_abandoned_build_is_completed_by_the_next_generation(env: Env) -> None:
    await published(env, TWO_PAIRS)

    async def crash() -> None:
        raise RuntimeError("worker lost")

    with pytest.raises(RuntimeError):
        await CaseBuilder(StopAfter(env, 1, crash), GATE, cp.CaseCaps(batch_cases=1)).run(TENANT_A)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.BUILD_IN_PROGRESS
    await expire_all(env)
    result = await builder(env).run(TENANT_A)
    assert (result.outcome, result.generation) == (BuildOutcome.SEALED, 2)
    assert len(await cases(env)) == 2  # one per pair, none duplicated


class CommitBeforeStart(PostgresCaseStore):
    """A decision that checked currency earlier commits between the reads and the start."""

    def __init__(self, env: Env, commit: object) -> None:
        super().__init__(env.worker)
        self.commit = commit

    async def start(self, tenant_id: UUID, start: BuildStart) -> None:
        await self.commit()  # type: ignore[operator]
        await super().start(tenant_id, start)


async def test_a_decision_committed_between_the_reads_and_the_start_makes_the_plan_stale(
    env: Env,
) -> None:
    from tests.integration.db.ingest_env import DATABASE
    from tests.integration.db.support import connect

    await covered_world(env, THREE_COPIES[:2])
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    [case] = await cases(env)
    async with connect(env.cluster, "spa_app", database=DATABASE) as app:
        transaction = await app.begin()
        await decide_in(app, case.id, "BUDGET_HOLDER_QUERY")  # current when it checked
        await published(env, [line(902, "Acme Widgets Ltd", "1250.00", "11/09/2026")], NOVEMBER)
        await redetect(env)
        result = await CaseBuilder(CommitBeforeStart(env, transaction.commit), GATE).run(TENANT_A)
    assert result.outcome is BuildOutcome.PLAN_STALE
    assert len(await env.sql("SELECT 1 FROM spa.case_build")) == 1  # nothing written
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED  # explicit rerun
