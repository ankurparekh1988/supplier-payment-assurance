"""Binding a started run to its investigation, case, requester and ledger run (AC4, AC6).

The investigation path is the real one (``inv``), over a world built fresh for each test,
so a test that moves a case's head or rebuilds changes nothing for the next.
"""

# The fixtures are imported from the investigation tests; each test names them.
# ruff: noqa: F811
import asyncio
from collections.abc import Callable
from dataclasses import dataclass, replace
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import TextClause, text

from spa.adapters.councils.leeds import SPEC as LEEDS
from spa.adapters.councils.synthetic import SPEC as SYNTHETIC
from spa.agent.ports import AgentRefusal, Rows, RunBinding, RunningRun
from spa.agent.seal import SEAL
from spa.app.ingest import SourceSpec
from spa.app.spend_runs import Runs, Takeover, TakeoverKind
from spa.app.tasks import HumanActor, ServiceActor, Task
from spa.db import agent_session
from spa.db.agent_session import PostgresAgentReads
from spa.domain.ledger import RUN_WALL_CLOCK, run_id
from tests.integration.db.agent_env import agent
from tests.integration.db.case_env import builder, covered_world, line, published, redetect
from tests.integration.db.ingest_env import DATABASE, TENANT_A, ingest_db, open_env  # noqa: F401
from tests.integration.db.people import ANALYST, ANALYST_2, REVIEWER, seed_people
from tests.integration.db.support import Cluster, connect, require_database, run
from tests.integration.db.test_investigations import (
    THREE_CASES,
    Built,
    Inv,
    _build,
    inv,  # noqa: F401
)
from tests.tokens import DIRECTORY

require_database()
pytestmark = pytest.mark.integration

LEASE = 1
OCTOBER = date(2026, 10, 1)
MEMBERS = text("SELECT payment_id, restricted_class FROM spa.agent_member")


@pytest.fixture
def built(cluster: Cluster, ingest_db: str) -> Built:
    """A fresh world for each test (overrides the investigation tests' module world)."""

    async def build() -> Built:
        async with open_env(cluster) as env:
            await seed_people(cluster)
            return Built(await _build(env, THREE_CASES, TENANT_A), [])

    fresh: Built = run(build())
    return fresh


@dataclass
class Started:
    """A run the real worker path claimed and this test took over as STARTED."""

    task: Task
    rid: UUID
    takeover: Takeover
    runs: Runs
    case_id: UUID


async def _started(inv: Inv, case_id: UUID | None = None, oid: UUID = ANALYST) -> Started:
    case_id = case_id or inv.cases_a[0].id
    assert (await inv.request(oid, case_id)).status_code == 202
    assert await inv.deliver(await inv.selected(case_id)) == ["done"]  # claimed, RUNNING
    event = await inv.selected(case_id)
    row = await inv.row(case_id)
    task = Task(event, row.id, HumanActor(oid, DIRECTORY))
    rid = run_id(event.tenant_id, row.id, row.run_no, row.attempt)
    runs = Runs(inv.ledger.ledger())
    takeover = await runs.take_over(rid, event.tenant_id, event.outbox_id, LEASE)
    assert takeover.kind is TakeoverKind.STARTED
    return Started(task, rid, takeover, runs, case_id)


async def _bind(inv: Inv, s: Started, **changes: Any) -> RunBinding | AgentRefusal:
    async with agent(inv.data) as (engine, _):
        reads = PostgresAgentReads(engine, changes.pop("authority", s.runs), clock=inv.ledger.clock)
        return await reads.bind_run(
            changes.pop("task", s.task),
            changes.pop("rid", s.rid),
            changes.pop("lease_gen", LEASE),
            changes.pop("takeover", s.takeover),
        )


async def _read(
    inv: Inv, s: Started, scope: RunBinding, template: TextClause = MEMBERS
) -> Rows | AgentRefusal:
    async with agent(inv.data) as (engine, _):
        reads = PostgresAgentReads(
            engine, s.runs, clock=inv.ledger.clock, templates={"t": str(template)}
        )
        return await reads.read(scope, "t", {}, 10)


async def _recheck(inv: Inv, s: Started, scope: RunBinding) -> AgentRefusal | None:
    async with agent(inv.data) as (engine, _):
        return await PostgresAgentReads(engine, s.runs, clock=inv.ledger.clock).recheck(scope)


_REVOKE = text(
    "UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o AND revoked_at IS NULL"
)


def _bound(result: object) -> RunBinding:
    assert isinstance(result, RunBinding), result
    return result


async def _set_status(inv: Inv, case_id: UUID, status: str) -> None:
    async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(
            text("UPDATE spa.review_case SET status = :s WHERE id = :c"),
            {"s": status, "c": case_id},
        )


async def _head(inv: Inv, case_id: UUID) -> Any:
    [head] = await inv.sql(
        "SELECT c.revision_no, c.version, b.id AS build_id, b.generation FROM spa.review_case c "
        "JOIN spa.case_build_case p ON p.case_id = c.id AND p.revision_no = c.revision_no "
        "JOIN spa.case_build b ON b.id = p.build_id WHERE c.id = :c "
        "ORDER BY b.generation DESC LIMIT 1",
        c=case_id,
    )
    return head


async def _rebuilt(inv: Inv, october: list[list[str]]) -> None:
    """Publish a new October version, re-detect and build again."""
    quiet = line(910, "Quiet Supplier Ltd", "75.00", "10/10/2026")
    await published(inv.data, [quiet, *october], OCTOBER)
    await redetect(inv.data)
    assert (await builder(inv.data).run(TENANT_A)).outcome.value == "SEALED"


async def test_head_statement_returns_case_version_and_binding_holds_it(inv: Inv) -> None:
    # The version is read with the status in the one head statement (a non-final decision
    # advances it with status, revision and build unchanged).
    s = await _started(inv)
    head = await _head(inv, s.case_id)
    assert _bound(await _bind(inv, s)).case_version == head.version


async def test_same_lease_started_takeover_binds(inv: Inv) -> None:
    s = await _started(inv)
    row = await inv.row(s.case_id)
    head = await _head(inv, s.case_id)
    binding = _bound(await _bind(inv, s))
    assert binding == RunBinding(
        tenant_id=TENANT_A,
        requester_directory=DIRECTORY,
        requester_oid=ANALYST,
        investigation_id=row.id,
        run_no=row.run_no,
        attempt=row.attempt,
        run_id=s.rid,
        outbox_id=s.task.envelope.outbox_id,
        lease_gen=LEASE,
        ledger_generation=s.takeover.generation,
        dispatch_deadline=binding.dispatch_deadline,
        case_id=s.case_id,
        status="REVIEW_REQUIRED",
        case_version=head.version,
        revision_no=head.revision_no,
        build_id=head.build_id,
        build_generation=head.generation,
        restricted_class="STANDARD",
        perm_screening=False,
        seal=SEAL,
    )
    # A repeated same-lease takeover is STARTED again and keeps the original deadline.
    inv.ledger.clock.advance(seconds=30)
    again = await s.runs.take_over(s.rid, TENANT_A, s.task.envelope.outbox_id, LEASE)
    rebound = _bound(await _bind(inv, s, takeover=again))
    assert rebound.dispatch_deadline == binding.dispatch_deadline
    assert isinstance(await _read(inv, s, binding), Rows)


@pytest.mark.parametrize(
    "kind",
    [TakeoverKind.INTERRUPTED, TakeoverKind.CLOSING, TakeoverKind.CLOSED, TakeoverKind.MISSING],
)
async def test_non_started_takeover_is_refused(inv: Inv, kind: TakeoverKind) -> None:
    s = await _started(inv)
    other = Takeover(kind, s.takeover.generation)
    assert await _bind(inv, s, takeover=other) is AgentRefusal.RUN_NOT_STARTED


class _AlwaysRunning:
    """An authority that vouches for any run id, to reach the database's own check."""

    def __init__(self, real: Runs, rid: UUID) -> None:
        self._real, self._rid = real, rid

    async def running(
        self, run_id: UUID, tenant_id: UUID, outbox_id: UUID, lease_gen: int
    ) -> RunningRun | AgentRefusal:
        return await self._real.running(self._rid, tenant_id, outbox_id, lease_gen)


async def test_a_stale_caller_rid_is_refused(inv: Inv) -> None:
    s = await _started(inv)
    row = await inv.row(s.case_id)
    stale = run_id(TENANT_A, row.id, row.run_no, row.attempt + 1)
    authority = _AlwaysRunning(s.runs, s.rid)
    assert await _bind(inv, s, rid=stale, authority=authority) is AgentRefusal.RUN_NOT_OWNED
    assert isinstance(await _bind(inv, s, authority=authority), RunBinding)  # the control


async def test_a_wrong_lease_with_unchanged_actor_and_outbox_is_refused(inv: Inv) -> None:
    s = await _started(inv)
    assert await _bind(inv, s, lease_gen=LEASE + 1) is AgentRefusal.RUN_NOT_OWNED


async def test_differing_takeover_and_authority_ledger_generations_are_refused(inv: Inv) -> None:
    s = await _started(inv)
    other = replace(s.takeover, generation=s.takeover.generation + 1)
    assert await _bind(inv, s, takeover=other) is AgentRefusal.RUN_NOT_STARTED


@pytest.mark.parametrize("change", ["outbox", "requester"])
async def test_a_changed_owner_is_refused(inv: Inv, change: str) -> None:
    s = await _started(inv)
    if change == "outbox":
        async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
            await admin.execute(text("SET LOCAL session_replication_role = replica"))
            await admin.execute(
                text("UPDATE spa.investigation SET selected_outbox_id = :o WHERE case_id = :c"),
                {"o": uuid4(), "c": s.case_id},
            )
        task = s.task
    else:  # another analyst, who may request too, but isn't this run's requester
        task = replace(s.task, actor=HumanActor(ANALYST_2, DIRECTORY))
    assert await _bind(inv, s, task=task) is AgentRefusal.RUN_NOT_OWNED


async def test_an_expired_original_deadline_is_refused(inv: Inv) -> None:
    s = await _started(inv)
    inv.ledger.clock.advance(seconds=RUN_WALL_CLOCK.total_seconds())
    assert await _bind(inv, s) is AgentRefusal.RUN_DEADLINE


async def test_expiry_while_waiting_on_a_lock_is_refused_before_release(inv: Inv) -> None:
    s = await _started(inv)
    async with connect(inv.cluster, "admin", database=DATABASE) as admin:
        await admin.begin()
        await admin.execute(
            text("SELECT 1 FROM spa.investigation WHERE case_id = :c FOR UPDATE"),
            {"c": s.case_id},
        )
        binding = asyncio.create_task(_bind(inv, s))
        await asyncio.sleep(0.3)  # waiting on the row lock, within the one-second timeout
        assert not binding.done()
        inv.ledger.clock.advance(seconds=RUN_WALL_CLOCK.total_seconds())
        await admin.commit()
    assert await binding is AgentRefusal.RUN_DEADLINE


async def test_a_service_actor_is_refused(inv: Inv) -> None:
    s = await _started(inv)
    task = replace(s.task, actor=ServiceActor("spa-worker"))
    assert await _bind(inv, s, task=task) is AgentRefusal.RUN_NOT_OWNED


async def test_two_builds_with_the_same_revision_bind_only_the_current_one(inv: Inv) -> None:
    s = await _started(inv)
    first = await _head(inv, s.case_id)
    await _rebuilt(inv, [line(911, "Quiet Supplier Ltd", "80.00", "11/10/2026")])
    current = await _head(inv, s.case_id)
    assert current.revision_no == first.revision_no and current.build_id != first.build_id
    binding = _bound(await _bind(inv, s))
    assert (binding.build_id, binding.build_generation) == (current.build_id, current.generation)
    older = replace(binding, build_id=first.build_id, build_generation=first.generation)
    assert await _read(inv, s, older) is AgentRefusal.CASE_CHANGED


async def test_a_head_move_after_binding_is_case_changed(inv: Inv) -> None:
    s = await _started(inv)
    binding = _bound(await _bind(inv, s))
    # A further copy, published in October, joins the case as a new revision.
    await _rebuilt(inv, [line(1, "Acme Widgets Ltd", "1250.00", "10/09/2026")])
    assert (await _head(inv, s.case_id)).revision_no == binding.revision_no + 1
    assert await _read(inv, s, binding) is AgentRefusal.CASE_CHANGED


async def test_a_status_change_with_unchanged_revision_is_case_changed(inv: Inv) -> None:
    s = await _started(inv)
    binding = _bound(await _bind(inv, s))
    await _set_status(inv, s.case_id, "INCOMPLETE")
    assert await _read(inv, s, binding) is AgentRefusal.CASE_CHANGED


@pytest.mark.parametrize("status", ["DISMISSED_BY_HUMAN", "SUPERSEDED"])
async def test_a_closed_or_superseded_case_is_refused(inv: Inv, status: str) -> None:
    s = await _started(inv)
    await _set_status(inv, s.case_id, status)
    assert await _bind(inv, s) is AgentRefusal.CASE_CLOSED


async def test_binding_checks_whole_case_provenance_under_the_agent_role(
    inv: Inv, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only the agent role can see a row here: the worker would read none and be refused.
    monkeypatch.setattr(
        agent_session,
        "_PROVENANCE",
        text(
            "SELECT provenance, restricted_class FROM spa.agent_case "
            "WHERE current_user = 'spa_agent_ro'"
        ),
    )
    s = await _started(inv)
    assert isinstance(await _bind(inv, s), RunBinding)
    # A new world: the original in synthetic September, its copy in published October.
    mixed = await _mixed(inv)
    s = await _started(inv, mixed)
    assert await _bind(inv, s) is AgentRefusal.PROVENANCE
    # Both months published under the recorded open licence: one class, so it binds.
    whole = await _two_months(inv, lambda _: LEEDS)
    s = await _started(inv, whole)
    assert isinstance(await _bind(inv, s), RunBinding)


async def _mixed(inv: Inv) -> UUID:
    """Rebuild the world as one case across a published and a synthetic month."""
    return await _two_months(inv, lambda p: LEEDS if p == OCTOBER else SYNTHETIC)


async def _two_months(inv: Inv, spec_of: Callable[[date], SourceSpec]) -> UUID:
    """Rebuild the world as one case across September and October, sourced by ``spec_of``."""
    await inv.data.clear()
    async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.exec_driver_sql("SET LOCAL session_replication_role = replica")
        await admin.exec_driver_sql(
            "TRUNCATE spa.processed_event, spa.poison_obligation, spa.outbox"
        )
    await covered_world(
        inv.data,
        [line(1, "Acme Widgets Ltd", "1250.00", "29/09/2026")],
        TENANT_A,
        others={OCTOBER: [line(2, "Acme Widgets Ltd", "1250.00", "02/10/2026")]},
        spec_of=spec_of,
    )
    assert (await builder(inv.data).run(TENANT_A)).outcome.value == "SEALED"
    [case] = await inv.sql("SELECT id FROM spa.review_case WHERE tenant_id = :t", t=TENANT_A)
    return UUID(str(case.id))


# --- Revocation and recheck (design §7.3) --------------------------------------------------

FAILS_IF_RUN = text("SELECT restricted_class, 1 / 0 AS never FROM spa.agent_case")
"""A template that fails if it runs at all: a refusal proves it never did."""
PAUSE = text("SELECT payment_id, restricted_class, pg_sleep(0.6) AS s FROM spa.agent_member")


async def test_revocation_committed_first_refuses_before_any_template(inv: Inv) -> None:
    s = await _started(inv)
    binding = _bound(await _bind(inv, s))
    assert await _recheck(inv, s, binding) is None  # the control
    await inv.sql(_REVOKE.text, o=ANALYST)
    assert await _read(inv, s, binding, FAILS_IF_RUN) is AgentRefusal.ACTOR_REVOKED
    assert await _recheck(inv, s, binding) is AgentRefusal.ACTOR_REVOKED


async def test_revocation_waiting_on_the_lock_then_committing_reads_as_revoked(inv: Inv) -> None:
    s = await _started(inv)
    binding = _bound(await _bind(inv, s))
    async with connect(inv.cluster, "admin", database=DATABASE) as admin:
        await admin.begin()
        await admin.execute(_REVOKE, {"o": ANALYST})  # holds the row lock, uncommitted
        reading = asyncio.create_task(_read(inv, s, binding, FAILS_IF_RUN))
        await asyncio.sleep(0.3)  # the share lock waits, within the one-second timeout
        assert not reading.done()
        await admin.commit()
    # READ COMMITTED re-checks the row after the wait: no live row, and no serialization error.
    assert await reading is AgentRefusal.ACTOR_REVOKED


async def test_lock_wins_then_the_next_recheck_refuses(inv: Inv) -> None:
    s = await _started(inv)
    binding = _bound(await _bind(inv, s))

    async def revoke() -> None:
        async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
            await admin.execute(_REVOKE, {"o": ANALYST})

    reading = asyncio.create_task(_read(inv, s, binding, PAUSE))
    await asyncio.sleep(0.25)  # the read holds its share lock, inside the template
    revoking = asyncio.create_task(revoke())
    await asyncio.sleep(0.15)
    assert not revoking.done()  # the revocation waits for the read's transaction to end
    assert isinstance(await reading, Rows)  # the tool returns
    await revoking
    assert await _recheck(inv, s, binding) is AgentRefusal.ACTOR_REVOKED


async def test_screening_lost_while_request_kept(inv: Inv) -> None:
    # A compliance reviewer requests a STANDARD case: no screening right is pinned.
    s = await _started(inv, oid=REVIEWER)
    binding = _bound(await _bind(inv, s))
    assert (binding.restricted_class, binding.perm_screening) == ("STANDARD", False)
    # A SCREENING scope for the same case, as if the case were classified.
    screening = replace(binding, restricted_class="SCREENING", perm_screening=True)
    assert await _recheck(inv, s, screening) is AgentRefusal.CASE_CHANGED  # right held
    async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(
            text(
                "UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o "
                "AND role = 'compliance_reviewer'"
            ),
            {"o": REVIEWER},
        )
        await admin.execute(
            text(
                "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, "
                "role) VALUES (:id, :t, :o, :d, 'MEMBER', 'assurance_analyst')"
            ),
            {"id": ANALYST_ROLE_FOR_REVIEWER, "t": TENANT_A, "o": REVIEWER, "d": DIRECTORY},
        )
    try:
        # Still allowed to request: the STANDARD case reads unchanged ...
        assert await _recheck(inv, s, binding) is None
        assert isinstance(await _read(inv, s, binding), Rows)
        # ... and a SCREENING case is no longer visible at the next lock.
        assert await _recheck(inv, s, screening) is AgentRefusal.CASE_NOT_VISIBLE
    finally:
        async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
            await admin.execute(text("SET LOCAL session_replication_role = replica"))
            await admin.execute(
                text("DELETE FROM spa.membership WHERE id = :id"),
                {"id": ANALYST_ROLE_FOR_REVIEWER},
            )


ANALYST_ROLE_FOR_REVIEWER = UUID("22000000-0000-4000-8000-0000000000f3")
"""The analyst role the reviewer is moved to, removed again after the test."""
