"""Each tool's evidence equals the requester's all-pages API projection (AC5, AC6).

The expected projection is computed from the real API responses (case detail, then every
page of members and flags) through the field map, never from the agent views; the guard
then has to release exactly that, rows and fields, no more and no fewer.
"""

# The fixtures are imported from the binding and investigation tests; each test names them.
# ruff: noqa: F811
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text

from spa.adapters.councils.leeds import SPEC as LEEDS
from spa.adapters.councils.synthetic import SPEC as SYNTHETIC
from spa.agent.guard import ToolGuard, ToolLimits, ToolRefusal, ToolResult
from spa.agent.ports import AgentRefusal, RunBinding
from spa.agent.seal import SEAL
from spa.db.agent_session import PostgresAgentReads
from spa.domain.evidence import Evidence, to_minor
from tests.integration.db.agent_env import agent
from tests.integration.db.case_env import builder, covered_world, line, published, redetect
from tests.integration.db.ingest_env import DATABASE, TENANT_A, TENANT_B, ingest_db  # noqa: F401
from tests.integration.db.people import ANALYST
from tests.integration.db.support import connect, require_database
from tests.integration.db.test_agent_binding import (
    LEASE,
    OCTOBER,
    Started,
    _bind,
    _head,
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

SEPTEMBER = date(2026, 9, 1)
MEMBERS = '{"template":"case_members"}'
MEMBER_FIELDS = {
    "role", "gross", "payment_date", "source", "period", "record_number", "reversal_status",
    "reversal_source", "credit_payment_id", "supplier_name",
}  # fmt: skip


def _detail(ref: str) -> str:
    return f'{{"template":"member_detail","payment_ref":"{ref}"}}'


@asynccontextmanager
async def _guarded(inv: Inv, s: Started, binding: RunBinding) -> AsyncIterator[ToolGuard]:
    async with agent(inv.data) as (engine, _):
        reads = PostgresAgentReads(engine, s.runs, clock=inv.ledger.clock)
        yield ToolGuard(binding, reads, ToolLimits(), clock=inv.ledger.clock)


async def _bound(inv: Inv, s: Started) -> RunBinding:
    binding = await _bind(inv, s)
    assert isinstance(binding, RunBinding), binding
    return binding


def _released(outcome: ToolResult | ToolRefusal) -> tuple[Evidence, ...]:
    assert isinstance(outcome, ToolResult), outcome
    return outcome.evidence


async def _all_pages(inv: Inv, case_id: UUID, kind: str) -> list[dict[str, Any]]:
    who = await inv.person(ANALYST)
    items: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:  # a page of one, so every page boundary is crossed
        params: dict[str, Any] = {"limit": 1, **({"cursor": cursor} if cursor else {})}
        page = await who.get(f"/api/v1/cases/{case_id}/{kind}", TENANT_A, params=params)
        assert page.status_code == 200, page.text
        items += page.json()["items"]
        cursor = page.json()["next_cursor"]
        if cursor is None:
            return items


def _uuid(value: str | None) -> UUID | None:
    return None if value is None else UUID(value)


async def _projection(inv: Inv, case_id: UUID) -> dict[str, Any]:
    """The requester's API view of the case, through the documented field map (§8.2)."""
    who = await inv.person(ANALYST)
    response = await who.get(f"/api/v1/cases/{case_id}", TENANT_A)
    assert response.status_code == 200, response.text
    d = response.json()["case"]
    members = await _all_pages(inv, case_id, "members")
    flags = await _all_pages(inv, case_id, "flags")
    return {
        "case": {
            "family": d["family"], "severity": d["severity"],
            "amount": to_minor(Decimal(d["amount"])), "n": d["members"],
            "exposure": to_minor(Decimal(d["potential_exposure"])),
            "reasons": d["incomplete_reasons"],
        },
        "revision_no": d["revision_no"],
        "members": [
            {
                "role": m["role"], "gross": to_minor(Decimal(m["gross"])),
                "payment_date": date.fromisoformat(m["payment_date"]), "source": m["source"],
                "period": date.fromisoformat(m["period"]), "record_number": m["record_number"],
                "reversal_status": m["reversal_status"],
                "reversal_source": m["reversal_source"],
                "credit_payment_id": _uuid(m["credit_payment_id"]),
                "supplier_name": m["supplier_name"],
            }
            for m in members
        ],
        "payments": [UUID(m["payment_id"]) for m in members],
        "flags": [
            {
                "pair_key": f["pair_key"], "rule": f["rule"], "disposition": f["disposition"],
                "earlier_payment_id": UUID(f["earlier_payment_id"]),
                "later_payment_id": UUID(f["later_payment_id"]),
                "reversal_status": f["reversal_status"],
                "credit_payment_id": _uuid(f["credit_payment_id"]), "severity": f["severity"],
            }
            for f in flags
        ],
    }  # fmt: skip


async def _tools(inv: Inv, s: Started, binding: RunBinding) -> dict[str, Any]:
    """Every tool's release for the bound case, and each member again by its ref."""
    async with _guarded(inv, s, binding) as guard:
        [case] = _released(await guard.call("get_case", "{}"))
        members = _released(await guard.call("query_payments", MEMBERS))
        flags = _released(await guard.call("list_case_flags", "{}"))
        for n, member in enumerate(members, start=1):
            assert _released(await guard.call("query_payments", _detail(f"p{n}"))) == (member,)
    return {
        "case": dict(case.fields),
        "revision_no": case.revision_no,
        "members": [dict(m.fields) for m in members],
        "payments": [m.source_binding["payment_id"] for m in members],
        "flags": [dict(f.fields) for f in flags],
    }


async def _world(
    inv: Inv,
    september: Sequence[list[str]],
    others: dict[date, Sequence[list[str]]] | None = None,
    published_months: frozenset[date] = frozenset(),
) -> list[Any]:
    """Rebuild the world from these months; return tenant A's cases."""
    await inv.data.clear()
    async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.exec_driver_sql("SET LOCAL session_replication_role = replica")
        await admin.exec_driver_sql(
            "TRUNCATE spa.processed_event, spa.poison_obligation, spa.outbox"
        )
    await covered_world(
        inv.data, september, TENANT_A, others=others,
        spec_of=lambda p: LEEDS if p in published_months else SYNTHETIC,
    )  # fmt: skip
    assert (await builder(inv.data).run(TENANT_A)).outcome.value == "SEALED"
    return await inv.sql(
        "SELECT c.id, v.n FROM spa.review_case c JOIN spa.case_revision v "
        "ON v.case_id = c.id AND v.revision_no = c.revision_no WHERE c.tenant_id = :t "
        "ORDER BY v.amount DESC",
        t=TENANT_A,
    )


async def test_each_tool_equals_the_all_pages_api_projection(inv: Inv) -> None:
    await _build(inv.data, THREE_CASES, TENANT_B)  # the same files in a second tenant
    s = await _started(inv)
    expected = await _projection(inv, s.case_id)
    assert len(expected["members"]) >= 2 and len(expected["flags"]) >= 1  # known, non-empty
    actual = await _tools(inv, s, await _bound(inv, s))
    assert actual == expected
    assert all(set(m) == MEMBER_FIELDS for m in actual["members"])  # nothing more
    # The second tenant's payments are never among them.
    async with connect(inv.cluster, "admin", database=DATABASE) as admin:
        result = await admin.execute(
            text("SELECT id FROM spa.payment WHERE tenant_id = :t"), {"t": TENANT_B}
        )
        others = {r.id for r in result}
    assert others and not others & set(actual["payments"])


async def test_three_members_become_two_and_the_old_ref_is_out_of_scope(inv: Inv) -> None:
    # Two members in September, the third in October; October is then published again
    # without it, so the same case moves to a revision of two (republishing September
    # would supersede the case instead: its payments would be new rows).
    september = [
        line(1, "Acme Widgets Ltd", "1250.00", "26/09/2026"),
        line(2, "Acme Widgets Ltd", "1250.00", "28/09/2026"),
    ]
    third = line(3, "Acme Widgets Ltd", "1250.00", "02/10/2026")
    [case] = [c for c in await _world(inv, september, {OCTOBER: [third]}) if c.n == 3]
    s = await _started(inv, case.id)
    old = await _bound(inv, s)
    async with _guarded(inv, s, old) as guard:
        withdrawn = _released(await guard.call("query_payments", MEMBERS))
        assert len(withdrawn) == 3
        await published(inv.data, [line(910, "Quiet Supplier Ltd", "75.00", "10/10/2026")], OCTOBER)
        await redetect(inv.data)
        assert (await builder(inv.data).run(TENANT_A)).outcome.value == "SEALED"
        assert (await _head(inv, case.id)).revision_no == old.revision_no + 1
        moved = await guard.call("query_payments", _detail("p3"))
        assert isinstance(moved, ToolRefusal) and moved.code is AgentRefusal.CASE_CHANGED
    # A fresh binding (the next attempt) is pinned to the new head and never sees p3.
    fresh = await _bound(inv, s)
    assert (fresh.case_id, fresh.revision_no) == (case.id, old.revision_no + 1)
    expected = await _projection(inv, case.id)
    assert len(expected["members"]) == 2
    assert await _tools(inv, s, fresh) == expected
    async with _guarded(inv, s, fresh) as guard:
        assert len(_released(await guard.call("query_payments", MEMBERS))) == 2
        gone = await guard.call("query_payments", _detail("p3"))
        assert isinstance(gone, ToolRefusal) and gone.code is AgentRefusal.OUT_OF_SCOPE
    [lost] = {w.source_binding["payment_id"] for w in withdrawn} - set(expected["payments"])
    assert lost not in {e.source_binding.get("payment_id") for e in guard.registered.values()}


async def test_no_unrelated_same_supplier_payment_or_alias(inv: Inv) -> None:
    september = [
        line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
        line(2, "Acme Widgets Ltd", "1250.00", "05/09/2026"),
        line(3, "Acme Widgets Ltd", "900.00", "03/09/2026"),  # another case, same supplier
        line(4, "Acme Widgets Ltd", "900.00", "06/09/2026"),
        line(5, "Acme Widgets Ltd", "77.00", "12/09/2026"),  # in no case
        line(6, "ACME WIDGETS LIMITED", "1250.00", "20/09/2026", ref="ALIAS-1"),
    ]
    cases = await _world(inv, september)
    assert len(cases) >= 2
    s = await _started(inv, cases[0].id)
    expected = await _projection(inv, cases[0].id)
    actual = await _tools(inv, s, await _bound(inv, s))
    assert actual == expected and len(actual["payments"]) >= 2
    acme = await inv.sql(
        "SELECT id FROM spa.payment WHERE tenant_id = :t AND supplier_name ILIKE 'acme%'",
        t=TENANT_A,
    )
    outside = {a.id for a in acme} - set(actual["payments"])
    assert len(outside) >= 3  # the other case's two, the lone payment and the alias
    for member in actual["members"]:
        assert set(member) == MEMBER_FIELDS  # no reference, expense type, alias or key


async def test_mixed_case_refuses_at_binding_even_when_the_first_tool_omits_the_member(
    inv: Inv,
) -> None:
    # The original in synthetic September, its copy in published October.
    [case] = await _world(
        inv,
        [line(1, "Acme Widgets Ltd", "1250.00", "29/09/2026")],
        {OCTOBER: [line(2, "Acme Widgets Ltd", "1250.00", "02/10/2026")]},
        frozenset({OCTOBER}),
    )
    s = await _started(inv, case.id)
    before = {k: dict(v) for k, v in inv.ledger.docs().items()}
    assert await _bind(inv, s) is AgentRefusal.PROVENANCE
    # Refused before any tool: no guard can exist, and the ledger saw no reservation.
    assert {k: dict(v) for k, v in inv.ledger.docs().items()} == before


async def _unchecked(inv: Inv, s: Started) -> RunBinding:
    """A binding made without ``bind_run``, as a port that skipped it would hold."""
    row = await inv.row(s.case_id)
    head = await _head(inv, s.case_id)
    running = await s.runs.running(s.rid, TENANT_A, s.task.envelope.outbox_id, LEASE)
    assert not isinstance(running, AgentRefusal)
    [case] = await inv.sql("SELECT status, version FROM spa.review_case WHERE id = :c", c=s.case_id)
    return RunBinding(
        tenant_id=TENANT_A, requester_directory=DIRECTORY, requester_oid=ANALYST,
        investigation_id=row.id, run_no=row.run_no, attempt=row.attempt, run_id=s.rid,
        outbox_id=s.task.envelope.outbox_id, lease_gen=LEASE,
        ledger_generation=running.generation, dispatch_deadline=running.dispatch_deadline,
        case_id=s.case_id, status=case.status, case_version=case.version,
        revision_no=head.revision_no,
        build_id=head.build_id, build_generation=head.generation,
        restricted_class="STANDARD", perm_screening=False, seal=SEAL,
    )  # fmt: skip


async def test_per_call_provenance_refusal_exercised_directly(inv: Inv) -> None:
    [case] = await _world(
        inv,
        [line(1, "Acme Widgets Ltd", "1250.00", "29/09/2026")],
        {OCTOBER: [line(2, "Acme Widgets Ltd", "1250.00", "02/10/2026")]},
        frozenset({OCTOBER}),
    )
    s = await _started(inv, case.id)
    binding = await _unchecked(inv, s)
    for tool, raw in (("get_case", "{}"), ("list_case_flags", "{}"), ("query_payments", MEMBERS)):
        async with _guarded(inv, s, binding) as guard:  # each tool called first
            outcome = await guard.call(tool, raw)
            assert isinstance(outcome, ToolRefusal) and outcome.code is AgentRefusal.PROVENANCE
            assert dict(guard.registered) == {}


async def test_a_status_change_between_calls_is_case_changed(inv: Inv) -> None:
    s = await _started(inv)
    binding = await _bound(inv, s)
    async with _guarded(inv, s, binding) as guard:
        assert isinstance(await guard.call("get_case", "{}"), ToolResult)
        await _set_status(inv, s.case_id, "INCOMPLETE")  # still open, but not as bound
        moved = await guard.call("list_case_flags", "{}")
        assert isinstance(moved, ToolRefusal) and moved.code is AgentRefusal.CASE_CHANGED


async def test_a_matched_credit_counts_toward_whole_case_provenance(inv: Inv) -> None:
    # The original in synthetic September; the credit that reverses it, then the copy, in
    # published October. The copy is then re-pointed at September's synthetic manifest,
    # so the credit is the case's only published payment.
    [case] = await _world(
        inv,
        [line(1, "Acme Widgets Ltd", "5000.00", "30/09/2026")],
        {
            OCTOBER: [
                line(2, "Acme Widgets Ltd", "-5000.00", "01/10/2026"),
                line(3, "Acme Widgets Ltd", "5000.00", "02/10/2026"),
            ]
        },
        frozenset({OCTOBER}),
    )
    async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(text("SET LOCAL session_replication_role = replica"))
        await admin.execute(
            text(
                "UPDATE spa.payment p SET manifest_id = o.manifest_id FROM spa.case_payment cp, "
                "spa.payment o WHERE cp.case_id = :c AND cp.role = 'COPY' "
                "AND p.id = cp.payment_id AND o.id = (SELECT payment_id FROM spa.case_payment "
                "WHERE case_id = :c AND role = 'ORIGINAL')"
            ),
            {"c": case.id},
        )
    members = await _all_pages(inv, case.id, "members")
    assert [m["provenance"] for m in members] == ["SYNTHETIC", "SYNTHETIC"]
    assert sum(m["credit_payment_id"] is not None for m in members) == 1
    s = await _started(inv, case.id)
    assert await _bind(inv, s) is AgentRefusal.PROVENANCE
    binding = await _unchecked(inv, s)
    for tool, raw in (("get_case", "{}"), ("query_payments", MEMBERS)):
        async with _guarded(inv, s, binding) as guard:
            outcome = await guard.call(tool, raw)
            assert isinstance(outcome, ToolRefusal) and outcome.code is AgentRefusal.PROVENANCE
