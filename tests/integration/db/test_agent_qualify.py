"""The qualification scope (AC12 offline, design §14.1).

``qualify`` reads a terminal ``INCOMPLETE(agent_not_available)`` investigation (the AC8
shape) through the same locked rights, head, provenance, role switch, settings and
templates as a production binding; ``bind_run`` still refuses that investigation.
"""

# The fixtures are imported from the binding and investigation tests; each test names them.
# ruff: noqa: F811
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from spa.agent.guard import ToolGuard, ToolLimits
from spa.agent.ports import AgentRefusal, QualificationScope, Rows
from spa.agent.seal import SEAL
from spa.agent.tools import parse, scoped_args
from spa.app.spend_runs import Runs, TakeoverKind
from spa.app.tasks import HumanActor, Task
from spa.db.agent_qualify import qualify
from spa.db.agent_session import PostgresAgentReads
from spa.domain.envelope import Envelope
from spa.domain.ledger import run_id
from tests.integration.db.agent_env import agent
from tests.integration.db.ingest_env import DATABASE, TENANT_A, TENANT_B, ingest_db  # noqa: F401
from tests.integration.db.people import ANALYST, ANALYST_2
from tests.integration.db.support import connect, require_database
from tests.integration.db.test_agent_binding import (
    LEASE,
    _head,
    _mixed,
    _set_status,
    _started,
    built,  # noqa: F401
)
from tests.integration.db.test_investigations import (
    THREE_CASES,
    Inv,
    _build,
    inv,  # noqa: F401
)
from tests.tokens import DIRECTORY

require_database()
pytestmark = pytest.mark.integration

REQUESTER = (DIRECTORY, ANALYST)


async def _ac8(inv: Inv, case_id: UUID | None = None) -> Any:
    """A real run finished by the worker as ``INCOMPLETE(agent_not_available)``."""
    case_id = case_id or inv.cases_a[0].id
    assert (await inv.request(ANALYST, case_id)).status_code == 202
    await inv.drain()
    row = await inv.row(case_id)
    assert (row.state, row.reason_code, row.in_flight) == (
        "INCOMPLETE", "agent_not_available", False,
    )  # fmt: skip
    return row


async def _qualify(
    inv: Inv, investigation_id: UUID, requester: tuple[UUID, UUID] = REQUESTER
) -> QualificationScope | AgentRefusal:
    async with agent(inv.data) as (engine, _):
        return await qualify(engine, TENANT_A, investigation_id, requester)


async def _scope(inv: Inv, investigation_id: UUID) -> QualificationScope:
    scope = await _qualify(inv, investigation_id)
    assert isinstance(scope, QualificationScope), scope
    return scope


async def _set_investigation(
    inv: Inv, investigation_id: UUID, state: str, reason: str | None
) -> None:
    async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(
            text("UPDATE spa.investigation SET state = :s, reason_code = :r WHERE id = :i"),
            {"s": state, "r": reason, "i": investigation_id},
        )


async def test_terminal_ac8_fixture_qualifies_and_production_binding_refuses(inv: Inv) -> None:
    row = await _ac8(inv)
    head = await _head(inv, row.case_id)
    scope = await _scope(inv, row.id)
    assert scope == QualificationScope(
        tenant_id=TENANT_A, requester_directory=DIRECTORY, requester_oid=ANALYST,
        case_id=row.case_id, status="REVIEW_REQUIRED", revision_no=head.revision_no,
        build_id=head.build_id, build_generation=head.generation, restricted_class="STANDARD",
        perm_screening=False, deadline=scope.deadline, seal=SEAL,
    )  # fmt: skip
    assert timedelta(seconds=25) < scope.deadline - datetime.now(UTC) <= timedelta(seconds=30)
    # The production binding refuses the same investigation: its run is over.
    *_, last = await inv.tasks(row.case_id)  # the run event, no longer selected
    event = Envelope(
        last.id, last.tenant_id, last.event_type, last.dedup_key, last.created_at,
        last.replay_count,
    )  # fmt: skip
    task = Task(event, row.id, HumanActor(ANALYST, DIRECTORY))
    rid = run_id(TENANT_A, row.id, row.run_no, row.attempt)
    runs = Runs(inv.ledger.ledger())
    takeover = await runs.take_over(rid, TENANT_A, event.outbox_id, LEASE)
    assert takeover.kind is not TakeoverKind.STARTED
    forged = replace(takeover, kind=TakeoverKind.STARTED)
    async with agent(inv.data) as (engine, _):
        reads = PostgresAgentReads(engine, runs, clock=inv.ledger.clock)
        assert await reads.bind_run(task, rid, LEASE, takeover) is AgentRefusal.RUN_NOT_STARTED
        assert await reads.bind_run(task, rid, LEASE, forged) is AgentRefusal.RUN_NOT_STARTED


async def test_qualify_refuses_running_or_other_terminal_states(inv: Inv) -> None:
    running = await inv.row((await _started(inv)).case_id)
    assert running.state == "RUNNING"
    assert await _qualify(inv, running.id) is AgentRefusal.RUN_NOT_STARTED
    done = await _ac8(inv, inv.cases_a[1].id)
    for state, reason in (("FAILED", "actor_revoked"), ("INCOMPLETE", "case_changed"),
                          ("DRAFTED", None)):  # fmt: skip
        await _set_investigation(inv, done.id, state, reason)
        assert await _qualify(inv, done.id) is AgentRefusal.RUN_NOT_STARTED, state
    await _set_investigation(inv, done.id, "INCOMPLETE", "agent_not_available")
    assert isinstance(await _qualify(inv, done.id), QualificationScope)  # the control
    other = (DIRECTORY, ANALYST_2)
    assert await _qualify(inv, done.id, other) is AgentRefusal.RUN_NOT_OWNED
    assert await _qualify(inv, uuid4()) is AgentRefusal.RUN_NOT_OWNED


async def test_qualify_shares_rights_head_and_provenance_checks(inv: Inv) -> None:
    row = await _ac8(inv)
    await _set_status(inv, row.case_id, "DISMISSED_BY_HUMAN")
    assert await _qualify(inv, row.id) is AgentRefusal.CASE_CLOSED
    await _set_status(inv, row.case_id, "REVIEW_REQUIRED")
    assert isinstance(await _qualify(inv, row.id), QualificationScope)  # the control
    await inv.sql("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o", o=ANALYST)
    assert await _qualify(inv, row.id) is AgentRefusal.ACTOR_REVOKED
    await inv.sql("UPDATE spa.membership SET revoked_at = NULL WHERE subject_oid = :o", o=ANALYST)
    # A new world: the original in synthetic September, its copy in published October.
    mixed = await _ac8(inv, await _mixed(inv))
    assert await _qualify(inv, mixed.id) is AgentRefusal.PROVENANCE


async def test_qualify_shares_templates_and_ref_scope_validation(inv: Inv) -> None:
    row = await _ac8(inv)
    scope = await _scope(inv, row.id)
    async with agent(inv.data) as (engine, _):
        reads = PostgresAgentReads(engine, Runs(inv.ledger.ledger()))
        members = await reads.read(scope, "case_members", {}, 50)
        assert isinstance(members, Rows)
        [pinned] = await inv.sql(
            "SELECT array_agg(payment_id) AS ids FROM spa.case_payment "
            "WHERE case_id = :c AND revision_no = :r",
            c=row.case_id, r=scope.revision_no,
        )  # fmt: skip
        ids = [UUID(str(m["payment_id"])) for m in members.rows]
        assert ids and sorted(ids) == sorted(pinned.ids)  # the worker's own read, non-empty
        for template in ("get_case", "list_case_flags"):
            found = await reads.read(scope, template, {}, 50)
            assert isinstance(found, Rows) and found.rows, template
        # The guard's own ref scope: issued refs resolve, any other is out of scope.
        payments = {f"p{n}": payment for n, payment in enumerate(ids, start=1)}
        request = parse("query_payments", '{"template":"member_detail","payment_ref":"p1"}')
        assert request is not None
        args = scoped_args(request, payments)
        assert args == {"payment_id": ids[0]}
        detail = await reads.read(scope, "member_detail", args, 1)
        assert isinstance(detail, Rows) and detail.rows == (members.rows[0],)
        outside = parse("query_payments", '{"template":"member_detail","payment_ref":"p99"}')
        assert outside is not None
        assert scoped_args(outside, payments) is AgentRefusal.OUT_OF_SCOPE


async def test_production_tool_guard_refuses_a_qualification_scope(inv: Inv) -> None:
    scope = await _scope(inv, (await _ac8(inv)).id)
    async with agent(inv.data) as (engine, _):
        reads = PostgresAgentReads(engine, Runs(inv.ledger.ledger()))
        with pytest.raises(TypeError):
            ToolGuard(scope, reads, ToolLimits())  # type: ignore[arg-type]


async def test_second_tenant_case_is_out_of_scope(inv: Inv) -> None:
    [foreign, *_] = await _build(inv.data, THREE_CASES, TENANT_B)
    scope = await _scope(inv, (await _ac8(inv)).id)
    async with connect(inv.cluster, "admin", database=DATABASE) as admin:
        result = await admin.execute(
            text("SELECT payment_id FROM spa.case_payment WHERE case_id = :c"), {"c": foreign.id}
        )
        foreign_payments = [r.payment_id for r in result]
    assert foreign_payments
    async with agent(inv.data) as (engine, _):
        reads = PostgresAgentReads(engine, Runs(inv.ledger.ledger()))
        moved = replace(scope, case_id=foreign.id)
        assert await reads.read(moved, "get_case", {}, 1) is AgentRefusal.CASE_NOT_VISIBLE
        for payment in foreign_payments:  # never reachable through the pinned case
            found = await reads.read(scope, "member_detail", {"payment_id": payment}, 1)
            assert isinstance(found, Rows) and found.rows == ()
