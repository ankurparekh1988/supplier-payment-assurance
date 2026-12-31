"""SPA-10 database proofs: each guard refuses its forgery, as the real roles (R88-03, R89).

Every forgery starts from rows the real build wrote and changes one thing, inside the
build's own open batch (``ForgingStore``) or directly as the worker or the API role, so
each refusal is the guard's and a valid control commits in the same fixture.
"""

from collections.abc import Awaitable, Callable
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.cases import BuildFencedError, BuildOutcome, CaseBuilder
from spa.app.staging import StagingPruner
from spa.db import cases as store
from spa.db import context
from spa.db.cases import PostgresCaseStore
from spa.db.source_scope import use_tenant
from spa.domain import case_plan as cp
from tests.ingest_fixtures import csv_bytes
from tests.integration.db.case_env import (
    GATE,
    builder,
    cases,
    covered_world,
    decide,
    line,
    published,
)
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    TENANT_B,
    Env,
    download,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import connect, require_database

require_database()
pytestmark = pytest.mark.integration

Hook = Callable[[AsyncConnection, UUID, UUID, cp.PlannedBatch], Awaitable[None]]

ACME = [
    line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
    line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),
    line(3, "Acme Widgets Ltd", "1250.00", "08/09/2026"),
    line(4, "Other Things Ltd", "300.00", "04/09/2026"),
]
TWO_SUPPLIERS = [
    *ACME[:3],
    line(5, "Beta Gadgets Ltd", "900.00", "03/09/2026"),
    line(6, "Beta Gadgets Ltd", "900.00", "06/09/2026"),
]


class ForgingStore(PostgresCaseStore):
    """The real store; ``hook`` runs inside each batch after its rows, before its receipt."""

    def __init__(
        self,
        env: Env,
        hook: Hook | None = None,
        seal_ok: bool = True,
        stop_at: int | None = None,
        drop_last: bool = False,
    ) -> None:
        super().__init__(env.worker)
        self.hook = hook
        self.seal_ok = seal_ok
        self.stop_at = stop_at
        self.drop_last = drop_last
        self.build_id: UUID | None = None

    async def publish(self, tenant_id: UUID, build_id: UUID, batch: cp.PlannedBatch) -> None:
        self.build_id = build_id
        if batch.batch_no == self.stop_at:
            raise BuildFencedError("DEADLINE")

        async def work(connection: AsyncConnection) -> None:
            await use_tenant(connection, tenant_id)
            await self._fence(connection, tenant_id, build_id)
            await store._check_pins(connection, tenant_id, batch)
            if batch.kind == cp.COMPONENT:
                items = [i for i in batch.items if isinstance(i, cp.Projection)]
                items = items[:-1] if self.drop_last else items
                await store._write_components(
                    connection, tenant_id, build_id, batch.batch_no, items
                )
            else:
                sups = [i for i in batch.items if isinstance(i, cp.Supersession)]
                await store._write_supersessions(
                    connection, tenant_id, build_id, batch.batch_no, sups
                )
            if self.hook is not None:
                await self.hook(connection, tenant_id, build_id, batch)
            await connection.execute(
                store._RECEIPT,
                {"t": tenant_id, "b": build_id, "n": batch.batch_no, "d": batch.items_digest},
            )

        await store._atomic(self._engine, work)

    async def seal(self, tenant_id: UUID, build_id: UUID, **seal: Any) -> None:
        if not self.seal_ok:
            raise BuildFencedError("DEADLINE")
        await super().seal(tenant_id, build_id, **seal)


async def forged(env: Env, hook: Hook) -> str:
    """Run a build whose first batch also runs ``hook``; return the database's refusal."""
    with pytest.raises(DBAPIError) as caught:
        await CaseBuilder(ForgingStore(env, hook), GATE).run(TENANT_A)
    return str(caught.value.orig)


async def _sql(connection: AsyncConnection, statement: str, **params: Any) -> None:
    await connection.execute(text(statement), params)


_REVISION_COLUMNS = [
    "tenant_id", "case_id", "revision_no", "family", "build_id", "anchor_payment_id",
    "grouping_key", "amount", "n", "m", "candidate_flags", "suppressed_flags", "severity",
    "reasons", "exposure", "digest", "restricted_class",
]  # fmt: skip


def _copy_revision(**set_: str) -> str:
    # A new case's revision 1, copied from the real one with columns replaced.
    cols = _REVISION_COLUMNS
    exprs = [set_.get(c, "c." if c != "case_id" else ":new") for c in cols]
    exprs = [e + c if e == "c." else e for e, c in zip(exprs, cols, strict=True)]
    return (
        f"INSERT INTO spa.case_revision ({', '.join(cols)}) SELECT {', '.join(exprs)} "
        "FROM spa.case_revision c WHERE c.case_id = :old AND c.revision_no = 1"
    )


async def _new_case(
    connection: AsyncConnection, old: UUID, new: UUID, build_id: UUID, status: str = "status"
) -> None:
    await _sql(
        connection,
        "INSERT INTO spa.review_case (tenant_id, id, case_key, case_type, family, status, "
        "version, revision_no, created_build_id, restricted_class) SELECT tenant_id, :new, "
        f"repeat('9', 64), case_type, family, {status}, 1, 1, :b, restricted_class "
        "FROM spa.review_case WHERE id = :old",
        new=new, old=old, b=build_id,
    )  # fmt: skip


async def _copy_case(
    connection: AsyncConnection,
    build_id: UUID,
    revision: dict[str, str] | None = None,
    flag_filter: str = "true",
    line_set: dict[str, str] | None = None,
    seal_flags: str = "(SELECT count(*) FROM spa.case_flag WHERE case_id = :new)",
    status: str = "status",
) -> UUID:
    """Write a second case copying the first one's revision, with one thing changed."""
    old = (await connection.execute(text("SELECT id FROM spa.review_case LIMIT 1"))).scalar_one()
    new = uuid4()
    await _new_case(connection, old, new, build_id, status)
    await _sql(connection, _copy_revision(**(revision or {})), old=old, new=new)
    await _sql(
        connection,
        "INSERT INTO spa.case_flag (tenant_id, case_id, revision_no, family, run_id, pair_key, "
        "rule, earlier_payment_id, later_payment_id, disposition, reversal_status, "
        "credit_payment_id, severity, restricted_class) SELECT tenant_id, :new, revision_no, "
        "family, run_id, pair_key, rule, earlier_payment_id, later_payment_id, disposition, "
        "reversal_status, credit_payment_id, severity, restricted_class FROM spa.case_flag f "
        f"WHERE f.case_id = :old AND {flag_filter}",
        old=old, new=new,
    )  # fmt: skip
    cols = [
        "tenant_id", "revision_no", "family", "payment_id", "role", "gross", "target_run_id",
        "reversal_source", "reversal_row_run_id", "reversal_status", "credit_payment_id",
        "contribution", "restricted_class",
    ]  # fmt: skip
    sets = line_set or {}
    await _sql(
        connection,
        f"INSERT INTO spa.case_payment (case_id, {', '.join(cols)}) SELECT :new, "
        + ", ".join(sets.get(c, f"p.{c}") for c in cols)
        + " FROM spa.case_payment p WHERE p.case_id = :old",
        old=old, new=new,
    )  # fmt: skip
    await _sql(
        connection,
        "INSERT INTO spa.case_revision_seal (tenant_id, case_id, revision_no, flags, lines) "
        f"SELECT tenant_id, :new, 1, {seal_flags}, "
        "(SELECT count(*) FROM spa.case_payment WHERE case_id = :new) "
        "FROM spa.review_case WHERE id = :new",
        new=new,
    )
    return new


# --- Revision finalization (SPA-09's seal pattern) ---


async def test_a_well_formed_copy_passes_every_revision_check(env: Env) -> None:
    # The valid control for the forgeries below: same rows, nothing changed.
    await published(env, ACME)

    async def copy(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        await _copy_case(c, b)

    result = await CaseBuilder(ForgingStore(env, copy, seal_ok=False), GATE).run(TENANT_A)
    assert result.outcome is BuildOutcome.DEADLINE  # the seal was withheld, nothing refused
    assert len(await env.sql("SELECT 1 FROM spa.case_revision_seal")) == 2


async def test_a_revision_never_commits_without_its_seal(env: Env) -> None:
    await published(env, ACME)

    async def unsealed(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        old = (await c.execute(text("SELECT id FROM spa.review_case"))).scalar_one()
        new = uuid4()
        await _new_case(c, old, new, b)
        await _sql(c, _copy_revision(), old=old, new=new)

    # Refused at commit: the batch rolls back and its receipt is never seen.
    result = await CaseBuilder(ForgingStore(env, unsealed), GATE).run(TENANT_A)
    assert result.outcome is BuildOutcome.COMMIT_UNKNOWN
    assert await env.sql("SELECT 1 FROM spa.case_revision") == []

    async def immediate(c: AsyncConnection, t: UUID, b: UUID, p: cp.PlannedBatch) -> None:
        await unsealed(c, t, b, p)
        await _sql(c, "SET CONSTRAINTS ALL IMMEDIATE")

    await expire_all(env)
    assert "commits only with its seal" in await forged(env, immediate)


async def expire_all(env: Env) -> None:
    """Let the next build start: every open build's deadline moved into the past."""
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(
            text("UPDATE spa.case_build SET started_at = started_at - interval '1 hour'")
        )


async def test_no_row_joins_a_sealed_revision(env: Env) -> None:
    await published(env, ACME)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    [case] = await cases(env)
    with pytest.raises(DBAPIError, match="case revision is sealed"):
        await env.as_worker(
            "INSERT INTO spa.case_payment (tenant_id, case_id, revision_no, family, payment_id, "
            "role, gross, reversal_source, reversal_status, contribution, restricted_class) "
            "SELECT :tid, :c, 1, 'SAME_SUPPLIER', p.id, 'COPY', p.amount, 'NO_RUN', 'UNKNOWN', "
            "p.amount, 'STANDARD' FROM spa.payment p WHERE p.amount = 300.00",
            tid=TENANT_A, c=case.id,
        )  # fmt: skip


@pytest.mark.parametrize(
    ("change", "message"),
    [
        ({"seal_flags": "1"}, "flags don't match"),
        ({"revision": {"candidate_flags": "1", "suppressed_flags": "1"}}, "flags don't match"),
        (
            {
                "flag_filter": "f.pair_key = (SELECT min(pair_key) FROM spa.case_flag)",
                "revision": {"candidate_flags": "1"},
            },
            "members and flags don't match",
        ),  # an orphan member: its only flag dropped, the counts made to agree
        ({"line_set": {"contribution": "0.00"}}, "lines don't match"),
        ({"line_set": {"role": "'COPY'"}}, "lines don't match"),
        ({"line_set": {"gross": "p.gross - 0.01"}}, "doesn't match its pinned evidence"),
        ({"revision": {"exposure": "c.exposure - 1"}}, "check constraint"),
        ({"revision": {"m": "c.n"}}, "check constraint"),
    ],
)
async def test_each_revision_forgery_is_refused(
    env: Env, change: dict[str, Any], message: str
) -> None:
    await published(env, ACME)

    async def forge(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        await _copy_case(c, b, **change)

    assert message in await forged(env, forge)


# --- Provenance: credits and own-run statuses are cited, never asserted ---


@pytest.mark.parametrize(
    ("line_set", "message"),
    [
        ({"credit_payment_id": "p.payment_id"}, "check constraint"),  # credit without MATCHED
        (
            {
                "reversal_status": "'MATCHED'",
                "reversal_source": "'ROW'",
                "reversal_row_run_id": "p.target_run_id",
                "credit_payment_id": "gen_random_uuid()",
            },
            "foreign key",
        ),  # a forged allocation
        (
            {
                "reversal_source": "'NO_RUN'",
                "reversal_status": "'UNKNOWN'",
                "target_run_id": "NULL",
                "reversal_row_run_id": "NULL",
            },
            "doesn't match its pinned evidence",
        ),
        ({"reversal_status": "'INCOMPLETE'"}, "doesn't match its pinned evidence"),
    ],
)
async def test_each_provenance_forgery_is_refused(
    env: Env, line_set: dict[str, str], message: str
) -> None:
    # The credit after the copies is contested by all three: every member has a stored row.
    await published(env, [*ACME, line(9, "Acme Widgets Ltd", "-1250.00", "09/09/2026")])

    async def forge(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        await _copy_case(c, b, line_set=line_set)

    assert message in await forged(env, forge)


async def test_a_derived_status_is_refused_where_a_row_is_stored(env: Env) -> None:
    await published(env, [*ACME, line(9, "Acme Widgets Ltd", "-1250.00", "09/09/2026")])
    derived = {"reversal_source": "'DERIVED'", "reversal_status": "'NONE'",
               "reversal_row_run_id": "NULL"}  # fmt: skip

    async def forge(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        await _copy_case(c, b, line_set=derived)

    assert "doesn't match its pinned evidence" in await forged(env, forge)


async def test_a_flag_copy_must_equal_its_pinned_flag(env: Env) -> None:
    await published(env, ACME)

    async def forge(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        old = (await c.execute(text("SELECT id FROM spa.review_case"))).scalar_one()
        new = uuid4()
        await _new_case(c, old, new, b)
        await _sql(c, _copy_revision(), old=old, new=new)
        await _sql(
            c,
            "INSERT INTO spa.case_flag (tenant_id, case_id, revision_no, family, run_id, "
            "pair_key, rule, earlier_payment_id, later_payment_id, disposition, reversal_status, "
            "credit_payment_id, severity, restricted_class) SELECT tenant_id, :new, 1, family, "
            "run_id, pair_key, rule, earlier_payment_id, later_payment_id, disposition, "
            "reversal_status, credit_payment_id, 'HIGH', restricted_class FROM spa.case_flag "
            "WHERE case_id = :old",
            old=old, new=new,
        )  # fmt: skip

    assert "doesn't match its pinned flag" in await forged(env, forge)


# --- Lifecycle and lineage ---


async def test_a_head_never_points_past_its_sealed_revisions(env: Env) -> None:
    await published(env, ACME)

    async def forge(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        await _sql(c, "UPDATE spa.review_case SET revision_no = 2, version = version + 1")

    assert "revision change refused" in await forged(env, forge)


async def test_lineage_pointers_are_set_once_to_an_active_case_and_links_only_to_decisions(
    env: Env,
) -> None:
    await published(env, TWO_SUPPLIERS)

    async def link(c: AsyncConnection, t: UUID, b: UUID, p: cp.PlannedBatch) -> None:
        [one, two] = (await c.execute(text("SELECT id, family FROM spa.review_case"))).all()
        await _sql(
            c,
            "INSERT INTO spa.case_link (tenant_id, case_id, related_case_id, family, build_id, "
            "batch_no, restricted_class) VALUES (:t, :a, :b2, :f, :b, :n, 'STANDARD')",
            t=t, a=one.id, b2=two.id, f=one.family, b=b, n=p.batch_no,
        )  # fmt: skip

    assert "must point at a decided case" in await forged(env, link)

    async def absorb_into_superseded(
        c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch
    ) -> None:
        [one, two] = (await c.execute(text("SELECT id FROM spa.review_case ORDER BY id"))).all()
        await _sql(c, "UPDATE spa.review_case SET status = 'SUPERSEDED', version = version + 1 "
                      "WHERE id = :a", a=one.id)  # fmt: skip
        await _sql(c, "UPDATE spa.review_case SET status = 'SUPERSEDED', superseded_by = :a, "
                      "version = version + 1 WHERE id = :b2", a=one.id, b2=two.id)  # fmt: skip

    await expire_all(env)
    assert "superseded_by refused" in await forged(env, absorb_into_superseded)


async def test_a_decided_case_never_changes(env: Env) -> None:
    await published(env, ACME)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        # Decided directly (the decision path is tested with the API); triggers bypassed.
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(text("UPDATE spa.review_case SET status = 'DISMISSED_BY_HUMAN'"))
    with pytest.raises(DBAPIError, match="a decided case never changes"):
        await env.as_worker("UPDATE spa.review_case SET updated_at = clock_timestamp()")


# --- Builds: generations, fences, receipts and the seal ---


async def test_a_generation_is_always_the_next_and_never_overlaps_an_open_build(env: Env) -> None:
    await published(env, ACME)
    result = await CaseBuilder(ForgingStore(env, seal_ok=False), GATE).run(TENANT_A)
    assert result.outcome is BuildOutcome.DEADLINE and result.generation == 1
    insert = (
        "INSERT INTO spa.case_build (tenant_id, id, generation, publish_seconds, target_digest, "
        "case_state_digest, plan_digest, targets, batches, projections, new_cases, revisions, "
        "links, supersessions) VALUES (:t, gen_random_uuid(), :g, 60, repeat('a', 64), "
        "repeat('a', 64), repeat('a', 64), 0, 0, 0, 0, 0, 0, 0)"
    )
    with pytest.raises(DBAPIError, match="must be the next one"):
        await env.as_worker(insert, t=TENANT_A, g=3)
    with pytest.raises(DBAPIError, match="a case build is in progress"):
        await env.as_worker(insert, t=TENANT_A, g=2)


async def test_an_old_or_expired_build_can_write_nothing(env: Env) -> None:
    await published(env, ACME)
    forging = ForgingStore(env, seal_ok=False)
    await CaseBuilder(forging, GATE).run(TENANT_A)
    old = forging.build_id
    assert old is not None
    await expire(env, old)
    target = (
        "INSERT INTO spa.case_build_target (tenant_id, build_id, source, period, version_state) "
        "VALUES (:t, :b, 'leeds-spending', '2030-01-01', 'PENDING')"
    )
    with pytest.raises(DBAPIError, match="not the newest open build"):
        await env.as_worker(target, t=TENANT_A, b=old)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    with pytest.raises(DBAPIError, match="not the newest open build"):
        await env.as_worker(target, t=TENANT_A, b=old)


async def expire(env: Env, build_id: UUID) -> None:
    """Move a build's start back past its deadline (the immutability trigger bypassed)."""
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(
            text("UPDATE spa.case_build SET started_at = started_at - interval '1 hour' "
                 "WHERE id = :b"), {"b": build_id},
        )  # fmt: skip


async def test_a_receipt_proves_its_batch_exactly(env: Env) -> None:
    await published(env, TWO_SUPPLIERS)

    async def extra(c: AsyncConnection, t: UUID, b: UUID, p: cp.PlannedBatch) -> None:
        # A valid second case, projected into this batch although the plan never had it.
        new = await _copy_case(c, b)
        await _sql(
            c,
            "INSERT INTO spa.case_build_case (tenant_id, build_id, batch_no, case_id, "
            "revision_no, family, digest, restricted_class) SELECT v.tenant_id, :b, :n, "
            "v.case_id, 1, v.family, v.digest, v.restricted_class FROM spa.case_revision v "
            "WHERE v.case_id = :new",
            b=b, n=p.batch_no, new=new,
        )  # fmt: skip

    assert "doesn't match its plan" in await forged(env, extra)
    await expire_all(env)
    with pytest.raises(DBAPIError, match="doesn't match its plan"):
        await CaseBuilder(ForgingStore(env, drop_last=True), GATE).run(TENANT_A)


async def test_tagged_rows_never_join_a_receipted_batch(env: Env) -> None:
    await published(env, ACME)
    forging = ForgingStore(env, seal_ok=False)
    await CaseBuilder(forging, GATE).run(TENANT_A)
    with pytest.raises(DBAPIError, match="already receipted"):
        await env.as_worker(
            "INSERT INTO spa.case_build_supersede (tenant_id, build_id, batch_no, case_id) "
            "SELECT tenant_id, :b, 1, id FROM spa.review_case",
            b=forging.build_id,
        )


async def test_the_seal_needs_every_planned_batch(env: Env) -> None:
    await published(env, TWO_SUPPLIERS)
    stopping = ForgingStore(env, stop_at=2)
    result = await CaseBuilder(stopping, GATE, cp.CaseCaps(batch_cases=1)).run(TENANT_A)
    assert result.outcome is BuildOutcome.DEADLINE
    with pytest.raises(DBAPIError, match="batches don't match its plan"):
        await env.as_worker(SEAL, t=TENANT_A, b=stopping.build_id)


SEAL = (
    "INSERT INTO spa.case_build_seal (tenant_id, build_id, aggregate, components, "
    "incomplete_components, gap_targets) VALUES (:t, :b, 0, 0, 0, 0)"
)


async def test_the_seal_refuses_targets_that_changed(env: Env) -> None:
    await published(env, ACME)
    forging = ForgingStore(env, seal_ok=False)
    await CaseBuilder(forging, GATE).run(TENANT_A)
    await stage_october(env)
    with pytest.raises(DBAPIError, match="targets aren't current"):
        await env.as_worker(SEAL, t=TENANT_A, b=forging.build_id)


async def stage_october(env: Env) -> None:
    """A new month arrives (staged only, so unresolved)."""
    staged = await env.ingestor(
        download(csv_bytes([line(1, "Late Ltd", "10.00", "03/10/2026")]))
    ).run(TENANT_A, date(2026, 10, 1))
    assert staged.manifest_id is not None


# --- Evidence currency: the constrained definer function (Q9) ---


async def _state_as(env: Env, mode: context.AuthMode | None, tenant: UUID | None) -> list[Any]:
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        if tenant is not None and mode is not None:
            await context.apply(app, context.TenantContext(tenant, mode))
        elif tenant is not None:
            await app.execute(text("SELECT set_config('app.tenant_id', :t, true)"),
                              {"t": str(tenant)})  # fmt: skip
        rows = await app.execute(
            text("SELECT generation, build_id, state FROM spa.case_evidence_state()")
        )
        return list(rows)


async def test_the_currency_function_fails_closed_for_every_mode_but_member_or_service(
    env: Env,
) -> None:
    await published(env, ACME)
    result = await builder(env).run(TENANT_A)
    member = await _state_as(env, context.AuthMode.MEMBER, TENANT_A)
    assert [tuple(r) for r in member] == [(1, result.build_id, "CURRENT")]
    assert [tuple(r) for r in await _state_as(env, context.AuthMode.SERVICE, TENANT_A)] == [
        (1, result.build_id, "CURRENT")
    ]
    assert await _state_as(env, None, TENANT_A) == []  # tenant without an auth mode
    assert await _state_as(env, None, None) == []  # nothing set
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        await app.execute(
            text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(TENANT_A)}
        )
        await app.execute(text("SELECT set_config('app.auth_mode', 'auditor', true)"))
        assert list(await app.execute(text("SELECT * FROM spa.case_evidence_state()"))) == []
    other = await _state_as(env, context.AuthMode.MEMBER, TENANT_B)
    assert [tuple(r) for r in other] == [(None, None, "NONE")]


async def test_the_currency_function_tracks_the_target_set_exactly(env: Env) -> None:
    # Equivalence with the worker's own computation (coverage and duplicate_current_run),
    # through every state a month can be in: new, pending, unresolved, unavailable,
    # resolved without a current run, republished.
    from tests.integration.db.case_env import detected, loaded

    september = await published(env, ACME)

    async def state() -> str:
        [row] = await _state_as(env, context.AuthMode.MEMBER, TENANT_A)
        return str(row.state)

    async def worker_says_current() -> bool:
        targets = await PostgresCaseStore(env.worker).targets(TENANT_A, 36)
        [build] = await env.sql(
            "SELECT target_digest FROM spa.case_build ORDER BY generation DESC LIMIT 1"
        )
        return bool(cp.target_digest(targets) == build.target_digest)

    async def agree(expected: str) -> None:
        assert await state() == expected
        assert await worker_says_current() is (expected == "CURRENT")

    async def rebuilt() -> None:
        assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
        await agree("CURRENT")

    await rebuilt()
    await stage_october(env)  # a new month, PENDING
    await agree("STALE")
    await rebuilt()
    [october] = await env.sql("SELECT id FROM spa.source_manifest WHERE period = '2026-10-01'")
    assert (await env.normalizer().run(TENANT_A, october.id)).ok  # CURRENT_UNRESOLVED
    await agree("STALE")
    await rebuilt()
    november = date(2026, 11, 1)
    staged = await env.ingestor(
        download(csv_bytes([line(1, "Later Ltd", "10.00", "03/11/2026")]))
    ).run(TENANT_A, november)
    await rebuilt()
    assert staged.manifest_id is not None
    await env.expire(staged.manifest_id)
    assert (await StagingPruner(env.staging(), GATE).run()).expired == 1  # UNAVAILABLE
    await agree("STALE")
    await rebuilt()
    republished = await loaded(env, ACME[:2])  # September's next version, a new manifest
    assert republished != september
    await agree("STALE")
    await rebuilt()
    await detected(env, republished)  # a current run appears for it
    await agree("STALE")
    await rebuilt()


async def test_the_currency_role_holds_exactly_its_reads(env: Env) -> None:
    rows = await env.sql(
        "SELECT table_name, column_name FROM information_schema.column_privileges "
        "WHERE grantee = 'spa_case_currency' AND privilege_type = 'SELECT' "
        "ORDER BY table_name, column_name"
    )
    got: dict[str, set[str]] = {}
    for r in rows:
        got.setdefault(r.table_name, set()).add(r.column_name)
    from tests.integration.db.registry import (
        ANOMALY_CURRENCY_READS,
        ANOMALY_SEAL_READS,
        CURRENCY_READS,
        PROVENANCE_READS,
    )

    expected: dict[str, set[str]] = {}
    # Evidence currency's reads, the provenance functions' (migration 0012) and anomaly
    # currency's (migration 0020).
    reads = [
        *CURRENCY_READS.items(),
        *PROVENANCE_READS.items(),
        *ANOMALY_CURRENCY_READS.items(),
        *ANOMALY_SEAL_READS.items(),
    ]
    for t, cols in reads:
        expected.setdefault(t.removeprefix("spa."), set()).update(
            c.strip() for c in cols.split(",")
        )
    views = {"month_current_version", "month_supplier_coverage"}
    assert {k: v for k, v in got.items() if k not in views} == expected
    members = await env.sql(
        "SELECT r.rolname FROM pg_auth_members m JOIN pg_roles r ON r.oid = m.roleid "
        "JOIN pg_roles u ON u.oid = m.member WHERE u.rolname = 'spa_case_currency'"
    )
    assert members == []
    for table in ("import_run", "source_manifest", "duplicate_run", "duplicate_flag"):
        async with connect(env.cluster, "spa_app", database=DATABASE) as app:
            with pytest.raises(DBAPIError, match="permission denied"):
                async with app.begin():
                    await app.execute(text(f"SELECT 1 FROM spa.{table} LIMIT 1"))


async def test_the_worker_can_never_decide(env: Env) -> None:
    with pytest.raises(DBAPIError, match="permission denied"):
        await env.as_worker(
            "INSERT INTO spa.review_decision (tenant_id, id, case_id, case_version, revision_no, "
            "build_id, decision, actor_directory, actor_oid, actor_pseudonym, actor_role, "
            "label_source, label_kind, rule_fingerprint, idempotency_key, request_digest, "
            "restricted_class) VALUES (:t, gen_random_uuid(), gen_random_uuid(), 1, 1, "
            "gen_random_uuid(), 'NOT_DUPLICATE', gen_random_uuid(), gen_random_uuid(), 's1:x', "
            "'assurance_analyst', 'HUMAN_REVIEW', 'WORKFLOW_DISPOSITION', repeat('a', 64), "
            "gen_random_uuid(), repeat('a', 64), 'STANDARD')",
            t=TENANT_A,
        )  # fmt: skip
    with pytest.raises(DBAPIError, match="permission denied"):
        await env.as_worker("UPDATE spa.review_case SET last_decision_id = NULL")


@pytest.mark.parametrize("bad", ["'NaN'", "'Infinity'", "'-Infinity'", "1e17"])
async def test_exposure_columns_refuse_non_finite_and_out_of_range_values(
    env: Env, bad: str
) -> None:
    await published(env, ACME)

    async def forge(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        await _copy_case(c, b, line_set={"contribution": f"{bad}::numeric"})

    message = await forged(env, forge)
    assert "check constraint" in message or "overflow" in message


# --- Decisions: bound to the locked, actual, current state (R89-03) ---

OID, TID = (
    UUID("00000000-0000-4000-8000-00000000d001"),
    UUID("00000000-0000-4000-8000-00000000d0d0"),
)
PSEUDONYM = "s1:" + "A" * 43
DECIDE = (
    "INSERT INTO spa.review_decision (tenant_id, id, case_id, case_version, revision_no, "
    "build_id, decision, actor_directory, actor_oid, actor_pseudonym, actor_role, label_source, "
    "label_kind, rule_fingerprint, idempotency_key, request_digest, restricted_class) VALUES "
    "(:t, :id, :c, :v, :r, :b, :d, :tid, :oid, :ps, 'assurance_analyst', 'HUMAN_REVIEW', "
    "'WORKFLOW_DISPOSITION', repeat('a', 64), gen_random_uuid(), repeat('b', 64), 'STANDARD')"
)
MOVE = (
    "UPDATE spa.review_case SET status = :s, version = version + 1, last_decision_id = :id, "
    "updated_at = clock_timestamp() WHERE id = :c"
)


async def _as_member(
    env: Env,
    work: Callable[[AsyncConnection], Awaitable[None]],
    mode: context.AuthMode | None = None,
) -> None:
    async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
        subject = context.IdentityContext(OID, TID)
        await context.apply(
            app, context.TenantContext(TENANT_A, mode or context.AuthMode.MEMBER, subject=subject)
        )
        await work(app)


async def test_a_decision_binds_to_the_case_as_it_stands_and_moves_it_exactly(env: Env) -> None:
    from tests.integration.db.case_env import covered_world

    await covered_world(env, TWO_SUPPLIERS)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    [one, two] = await cases(env)
    assert one.status == two.status == "REVIEW_REQUIRED"
    [build] = await env.sql("SELECT id FROM spa.case_build")

    def decision(case: UUID = one.id, **over: Any) -> dict[str, Any]:
        base = {"t": TENANT_A, "id": uuid4(), "c": case, "v": 1, "r": 1, "b": build.id,
                "d": "NOT_DUPLICATE", "tid": TID, "oid": OID, "ps": PSEUDONYM}  # fmt: skip
        return base | over

    async def refused(work: Callable[[AsyncConnection], Awaitable[None]], message: str) -> None:
        with pytest.raises(DBAPIError, match=message):
            await _as_member(env, work)

    async def decide_and_move(c: AsyncConnection, d: dict[str, Any], status: str) -> None:
        await _sql(c, DECIDE, **d)
        await _sql(c, MOVE, s=status, id=d["id"], c=d["c"])

    # A historical version, another person, a historical revision, a non-current build.
    await refused(lambda c: _sql(c, DECIDE, **decision(v=2)), "as it stands on current evidence")
    await refused(
        lambda c: _sql(c, DECIDE, **decision(b=uuid4())), "as it stands on current evidence"
    )
    await refused(lambda c: _sql(c, DECIDE, **decision(oid=uuid4())), "signed-in person")
    await refused(lambda c: _sql(c, DECIDE, **decision(r=2)), "as it stands on current")
    # Orphans, final and not: refused at commit.
    await refused(lambda c: _sql(c, DECIDE, **decision()), "only with its case transition")
    query = decision(d="BUDGET_HOLDER_QUERY")
    await refused(lambda c: _sql(c, DECIDE, **query), "only with its case transition")
    # The status must be the one the code names; the decision must be this case's.
    await refused(
        lambda c: decide_and_move(c, decision(), "CONFIRMED_BY_HUMAN"), "only with its decision"
    )
    wrong = decision()

    async def other_case(c: AsyncConnection) -> None:
        await _sql(c, DECIDE, **wrong)
        await _sql(c, MOVE, s="DISMISSED_BY_HUMAN", id=wrong["id"], c=two.id)

    await refused(other_case, "only with its decision")

    # Two decisions in one transaction: the first is no longer the case's last.
    async def twice(c: AsyncConnection) -> None:
        await decide_and_move(c, decision(d="BUDGET_HOLDER_QUERY"), "REVIEW_REQUIRED")
        await decide_and_move(c, decision(v=2), "DISMISSED_BY_HUMAN")

    await refused(twice, "only with its case transition")
    # An auditor never decides, whatever the row says (settings as an auditor's request).
    with pytest.raises(DBAPIError):
        async with connect(env.cluster, "spa_app", database=DATABASE) as app, app.begin():
            for key, value in (
                ("app.tenant_id", str(TENANT_A)),
                ("app.auth_mode", "auditor"),
                ("app.auth_oid", str(OID)),
                ("app.auth_tid", str(TID)),
            ):
                await app.execute(text("SELECT set_config(:k, :v, true)"), {"k": key, "v": value})
            await _sql(app, DECIDE, **decision())

    # The valid control: one decision, one exact transition, under the shared case lock.
    async def control(c: AsyncConnection) -> None:
        await decide_and_move(c, decision(), "DISMISSED_BY_HUMAN")
        held = await c.execute(
            text("SELECT mode FROM pg_locks WHERE locktype = 'advisory' AND granted "
                 "AND pid = pg_backend_pid()")
        )  # fmt: skip
        assert [r.mode for r in held] == ["ShareLock"]

    await _as_member(env, control)
    [decided] = [c for c in await cases(env) if c.id == one.id]
    assert (decided.status, decided.version) == ("DISMISSED_BY_HUMAN", 2)
    await refused(lambda c: _sql(c, DECIDE, **decision(v=2)), "as it stands on current evidence")


async def test_the_database_and_the_store_compute_the_same_case_lock_key(env: Env) -> None:
    key = store.case_lock_key(TENANT_A)
    expression = (
        "SELECT ('x' || substr(encode(sha256(int4send(9) || convert_to('spa.cases', 'UTF8') "
        "|| int4send(octet_length(convert_to(CAST(:t AS uuid)::text, 'UTF8'))) "
        "|| convert_to(CAST(:t AS uuid)::text, 'UTF8')), 'hex'), 1, 16))::bit(64)::bigint AS k"
    )
    [row] = await env.sql(expression, t=str(TENANT_A))
    assert row.k == key


# --- Final review fixes ---


async def test_a_new_case_is_decidable_only_if_its_revision_is_complete(env: Env) -> None:
    await published(env, ACME)  # one month: the case's revision is incomplete

    async def forge(c: AsyncConnection, t: UUID, b: UUID, _: cp.PlannedBatch) -> None:
        await _copy_case(c, b, status="'REVIEW_REQUIRED'")

    assert "status doesn't match its revision" in await forged(env, forge)


async def _admin(env: Env, statement: str, **params: Any) -> None:
    # A superuser edit (triggers and keys bypassed): the seal must still see it.
    async with connect(env.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(text(statement), params)


async def test_the_seal_proves_projections_and_supersessions_against_the_cases(env: Env) -> None:
    await published(env, ACME)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    # Republished without copies: the open case must be superseded by the next build.
    await published(env, [line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026")])
    forging = ForgingStore(env, seal_ok=False)
    await CaseBuilder(forging, GATE).run(TENANT_A)
    await _admin(env, "UPDATE spa.review_case SET status = 'REVIEW_REQUIRED'")
    with pytest.raises(DBAPIError, match="don't match the cases"):
        await env.as_worker(SEAL, t=TENANT_A, b=forging.build_id)


async def test_a_projection_must_name_its_cases_head_at_the_seal(env: Env) -> None:
    await published(env, ACME)
    forging = ForgingStore(env, seal_ok=False)
    await CaseBuilder(forging, GATE).run(TENANT_A)
    await _admin(env, "UPDATE spa.review_case SET revision_no = 2")
    with pytest.raises(DBAPIError, match="don't match the cases"):
        await env.as_worker(SEAL, t=TENANT_A, b=forging.build_id)


async def test_a_decided_case_never_gains_outgoing_links(env: Env) -> None:
    await published(env, TWO_SUPPLIERS)
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    await _admin(env, "UPDATE spa.review_case SET status = 'DISMISSED_BY_HUMAN'")
    # A far month outside September's scope: the next build has work, September stays.
    staged = await env.ingestor(
        download(csv_bytes([line(1, "Far Ltd", "10.00", "03/06/2028")]))
    ).run(TENANT_A, date(2028, 6, 1))
    assert staged.manifest_id is not None

    async def link(c: AsyncConnection, t: UUID, b: UUID, p: cp.PlannedBatch) -> None:
        [one, two] = (
            await c.execute(
                text("SELECT id, family FROM spa.review_case WHERE status = 'DISMISSED_BY_HUMAN'")
            )
        ).all()
        await _sql(
            c,
            "INSERT INTO spa.case_link (tenant_id, case_id, related_case_id, family, build_id, "
            "batch_no, restricted_class) VALUES (:t, :a, :b2, :f, :b, :n, 'STANDARD')",
            t=t, a=one.id, b2=two.id, f=one.family, b=b, n=p.batch_no,
        )  # fmt: skip

    assert "decided case never gains links" in await forged(env, link)


async def test_the_seal_refuses_a_payment_in_two_cases_of_one_family(env: Env) -> None:
    await published(env, TWO_SUPPLIERS)
    forging = ForgingStore(env, seal_ok=False)
    await CaseBuilder(forging, GATE).run(TENANT_A)
    acme, beta = [
        r.case_id for r in await env.sql("SELECT case_id FROM spa.case_revision ORDER BY n DESC")
    ]
    [moved] = await env.sql(
        "SELECT payment_id FROM spa.case_payment WHERE case_id = :c ORDER BY payment_id LIMIT 1",
        c=acme,
    )
    # One of Acme's payments, also written into Beta's revision of the same family.
    cols = (
        "tenant_id, revision_no, family, payment_id, role, gross, target_run_id, "
        "reversal_source, reversal_row_run_id, reversal_status, credit_payment_id, "
        "contribution, restricted_class"
    )
    await _admin(
        env,
        f"INSERT INTO spa.case_payment (case_id, {cols}) SELECT :beta, {cols} "
        "FROM spa.case_payment WHERE case_id = :acme AND payment_id = :p",
        acme=acme, beta=beta, p=moved.payment_id,
    )  # fmt: skip
    with pytest.raises(DBAPIError, match="a payment is in two cases of one family"):
        await env.as_worker(SEAL, t=TENANT_A, b=forging.build_id)
    sealed = (
        "SELECT 1 FROM spa.case_build_seal WHERE build_id = :b UNION ALL SELECT 1 "
        "FROM spa.audit_event WHERE action = 'case.build_sealed' AND object_id = :b"
    )
    assert await env.sql(sealed, b=forging.build_id) == []
    [state] = await _state_as(env, context.AuthMode.MEMBER, TENANT_A)
    assert state.state != "CURRENT" and state.build_id != forging.build_id, state
    # The control: without the extra row the same seal is accepted.
    await _admin(
        env, "DELETE FROM spa.case_payment WHERE case_id = :beta AND payment_id = :p",
        beta=beta, p=moved.payment_id,
    )  # fmt: skip
    await env.as_worker(SEAL, t=TENANT_A, b=forging.build_id)
    assert len(await env.sql(sealed, b=forging.build_id)) == 2  # the seal and its audit


async def test_the_decided_history_read_stops_one_past_the_limit_in_sql(env: Env) -> None:
    await covered_world(env, ACME[:3])  # decidable: its evidence is complete
    assert (await builder(env).run(TENANT_A)).outcome is BuildOutcome.SEALED
    [case] = await cases(env)
    await decide(env, case.id)
    # Two more decided revisions holding the same payments: the history follow-up cases
    # leave behind, copied as a superuser.
    for key in ("c", "d"):
        await _admin(
            env,
            "WITH c AS (INSERT INTO spa.review_case (tenant_id, id, case_key, case_type, "
            "family, status, version, revision_no, created_build_id, restricted_class) "
            "SELECT tenant_id, gen_random_uuid(), repeat(:k, 64), case_type, family, status, "
            "version, revision_no, created_build_id, restricted_class FROM spa.review_case "
            "WHERE id = :old RETURNING id), "
            f"r AS (INSERT INTO spa.case_revision ({', '.join(_REVISION_COLUMNS)}) SELECT "
            + ", ".join("c.id" if x == "case_id" else f"v.{x}" for x in _REVISION_COLUMNS)
            + " FROM spa.case_revision v, c WHERE v.case_id = :old RETURNING case_id), "
            "p AS (INSERT INTO spa.case_payment (case_id, tenant_id, revision_no, family, "
            "payment_id, role, gross, target_run_id, reversal_source, reversal_row_run_id, "
            "reversal_status, credit_payment_id, contribution, restricted_class) SELECT c.id, "
            "p.tenant_id, p.revision_no, p.family, p.payment_id, p.role, p.gross, "
            "p.target_run_id, p.reversal_source, p.reversal_row_run_id, p.reversal_status, "
            "p.credit_payment_id, p.contribution, p.restricted_class "
            "FROM spa.case_payment p, c WHERE p.case_id = :old RETURNING 1) "
            "INSERT INTO spa.review_decision (tenant_id, id, case_id, case_version, "
            "revision_no, build_id, decision, actor_directory, actor_oid, actor_pseudonym, "
            "actor_role, label_source, label_kind, rule_fingerprint, idempotency_key, "
            "request_digest, decided_at, restricted_class) SELECT d.tenant_id, "
            "gen_random_uuid(), c.id, d.case_version, d.revision_no, d.build_id, d.decision, "
            "d.actor_directory, d.actor_oid, d.actor_pseudonym, d.actor_role, d.label_source, "
            "d.label_kind, d.rule_fingerprint, gen_random_uuid(), d.request_digest, "
            "d.decided_at, d.restricted_class FROM spa.review_decision d, c "
            "WHERE d.case_id = :old",
            k=key, old=case.id,
        )  # fmt: skip
    [payment] = await env.sql(
        "SELECT payment_id FROM spa.case_payment WHERE case_id = :c LIMIT 1", c=case.id
    )
    reads = PostgresCaseStore(env.worker)
    assert len(await reads.decided(TENANT_A, [payment.payment_id], 3)) == 3
    with pytest.raises(cp.CaseCapError, match="LINEAGE_LIMIT"):
        await reads.decided(TENANT_A, [payment.payment_id], 1)
    # The sentinel is the statement's own: one past the limit, never the whole history.
    async with env.worker_transaction(TENANT_A) as connection:
        rows = await connection.execute(
            store._DECIDED, {"t": TENANT_A, "ids": [payment.payment_id], "cap": 2}
        )
        assert len(rows.all()) == 2
