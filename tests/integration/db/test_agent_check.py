"""The one-time agent-check qualification (SPA-23 §14.1), on a real AC8-shaped investigation.

It qualifies exactly one terminal ``INCOMPLETE(agent_not_available)`` investigation in the
test tenant whose private subject digest matches, then reads that case as the agent and
proves the isolation around it. Its one line holds codes and counts only.
"""

# The fixtures are imported from the binding and investigation tests; each test names them.
# ruff: noqa: F811
import re
import unicodedata
from collections.abc import AsyncIterator
from typing import Any
from uuid import UUID, uuid4

import pytest
from sqlalchemy import text

from spa.agent_check import CheckReport, agent_check, plain_name, subject_digest
from spa.db import context
from spa.db.agent_qualify import qualify
from spa.db.window_state import Admission
from tests.integration.db.agent_env import agent
from tests.integration.db.ingest_env import DATABASE, TENANT_A, TENANT_B, ingest_db  # noqa: F401
from tests.integration.db.support import connect, require_database
from tests.integration.db.test_agent_qualify import _ac8

# The module world: both tenants' cases, so the second tenant's real case is the fixture.
from tests.integration.db.test_investigations import Inv, built, inv  # noqa: F401

require_database()
pytestmark = pytest.mark.integration

CHECKS = (
    "subject", "qualify", "reads", "members", "scope", "base_tables", "functions",
    "views_unset", "views_auditor", "views_other_tenant",
)  # fmt: skip


def _digest(row: Any) -> str:
    return subject_digest(
        row.tenant_id, row.id, row.case_id, row.requester_directory, row.requester_oid
    )


async def _check(
    inv: Inv,
    subject: str,
    tenant: UUID = TENANT_A,
    *,
    other: UUID = TENANT_B,
    admission: Admission | None = None,
) -> CheckReport:
    async with agent(inv.data, admission) as (engine, _):
        return await agent_check(engine, subject, qualify, tenant=tenant, other_tenant=other)


async def _window(inv: Inv, state: str) -> None:
    async with connect(inv.cluster, "admin", database=DATABASE) as admin, admin.begin():
        await admin.execute(
            text("UPDATE spa.window_state SET state = :s, epoch = gen_random_uuid(), seq = 2"),
            {"s": state},
        )


@pytest.fixture
async def window(inv: Inv) -> AsyncIterator[None]:
    """The window open for an admitted engine, and its state restored afterwards."""
    [(before,)] = await inv.sql("SELECT state FROM spa.window_state")
    await _window(inv, "OPEN")
    try:
        yield
    finally:
        await _window(inv, before)


def test_subject_digest_is_sha256_of_the_versioned_canonical_json() -> None:
    import hashlib
    import json

    ids = [UUID(int=n) for n in range(1, 6)]
    canonical = json.dumps(
        {"kind": "spa23.agent-check/1", "tenant": str(ids[0]), "investigation": str(ids[1]),
         "case": str(ids[2]), "requester_directory": str(ids[3]), "requester_oid": str(ids[4])},
        sort_keys=True, separators=(",", ":"),
    )  # fmt: skip
    assert subject_digest(*ids) == hashlib.sha256(canonical.encode()).hexdigest()


async def test_agent_check_positive_reads_equal_the_workers_own_case_read(inv: Inv) -> None:
    row = await _ac8(inv)
    report = await _check(inv, _digest(row))
    assert report.ok, report.line()
    assert report.codes == CHECKS
    [pinned] = await inv.sql(
        "SELECT c.revision_no, count(p.payment_id) AS n FROM spa.review_case c "
        "JOIN spa.case_payment p ON p.case_id = c.id AND p.revision_no = c.revision_no "
        "WHERE c.id = :c GROUP BY c.revision_no",
        c=row.case_id,
    )
    flags = await inv.sql(
        "SELECT 1 FROM spa.case_flag f JOIN spa.review_case c ON c.id = f.case_id "
        "AND c.revision_no = f.revision_no WHERE f.case_id = :c",
        c=row.case_id,
    )
    names = await inv.sql(
        "SELECT DISTINCT p.supplier_name FROM spa.case_payment cp JOIN spa.payment p "
        "ON p.id = cp.payment_id JOIN spa.review_case c ON c.id = cp.case_id "
        "AND c.revision_no = cp.revision_no WHERE cp.case_id = :c",
        c=row.case_id,
    )
    nfc = {unicodedata.normalize("NFC", r.supplier_name) for r in names
           if r.supplier_name and r.supplier_name.strip()}  # fmt: skip
    assert report.counts["members"] == pinned.n > 0
    assert report.counts["revision"] == pinned.revision_no
    assert report.counts["flags"] == len(flags)
    assert report.counts["distinct_names"] == len(nfc)
    assert report.counts["longest_name_bytes"] == max(len(n.encode()) for n in nfc)
    assert report.counts["plain_names"] == int(all(plain_name(n) for n in nfc))
    # The hosted-run mode requires exactly these fields, in this order.
    assert list(report.counts) == [
        "case_ref", "revision", "members", "flags", "distinct_names", "plain_names",
        "longest_name_bytes",
    ]  # fmt: skip


async def test_agent_check_sets_the_synthetic_test_tenant_first(inv: Inv) -> None:
    row = await _ac8(inv)  # in TENANT_A
    report = await _check(inv, _digest(row), tenant=TENANT_B)
    assert not report.ok
    assert report.codes == ("subject_count",)
    assert report.counts == {"candidates": 0}  # never a scan across tenants


async def test_agent_check_needs_exactly_one_matching_terminal_subject(inv: Inv) -> None:
    absent = await _check(inv, "0" * 64)
    assert (absent.ok, absent.codes, absent.counts) == (
        False,
        ("subject_count",),
        {"candidates": 0},
    )
    first = await _ac8(inv)
    mismatch = await _check(inv, "0" * 64)
    assert (mismatch.ok, mismatch.codes) == (False, ("subject_mismatch",))
    await _ac8(inv, inv.cases_a[1].id)  # a second eligible row
    two = await _check(inv, _digest(first))  # refused although one digest matches
    assert (two.ok, two.codes, two.counts) == (False, ("subject_count",), {"candidates": 2})


async def test_agent_check_matches_the_subject_digest_privately(inv: Inv) -> None:
    row = await _ac8(inv)
    digest = _digest(row)
    for report in (await _check(inv, digest), await _check(inv, "f" * 64)):
        assert digest not in report.line() and "f" * 16 not in report.line()


async def test_agent_check_reports_codes_and_counts_only(inv: Inv) -> None:
    row = await _ac8(inv)
    line = (await _check(inv, _digest(row))).line()
    assert re.fullmatch(r"agent_check result=ok codes=[a-z_,]+( [a-z_]+=[0-9a-f]+)+", line), line
    fields = dict(f.split("=", 1) for f in line.split(" ")[1:])
    assert re.fullmatch(r"[0-9a-f]{16}", fields["case_ref"])
    for value in (row.id, row.case_id, row.tenant_id, row.requester_oid):
        assert str(value) not in line and str(value).replace("-", "")[:8] not in line


@pytest.mark.parametrize(
    ("leak", "code"),
    [("refused:case_payment", "base_tables"), ("refused:case_evidence_state", "functions"),
     ("views:unset", "views_unset"), ("views:auditor", "views_auditor"),
     ("views:other", "views_other_tenant")],
)  # fmt: skip
async def test_each_isolation_leak_fails_the_check(
    inv: Inv, monkeypatch: pytest.MonkeyPatch, leak: str, code: str
) -> None:
    import spa.agent_check as module

    row = await _ac8(inv)
    real_refused, real_views = module._refused, module._view_rows

    async def refused(engine: Any, statement: str, scope: Any) -> bool:
        if leak.startswith("refused:") and leak.split(":")[1] in statement:
            return False  # the statement was allowed
        return await real_refused(engine, statement, scope)

    async def views(engine: Any, tenant_context: Any, pin: Any) -> int:
        mode = None if tenant_context is None else tenant_context.auth_mode.value
        kind = {None: "unset", "auditor": "auditor"}.get(mode, "other")
        if kind == "other" and tenant_context.tenant_id != TENANT_A:
            kind = "own"  # the second tenant's own control: it must show rows
        if leak == f"views:{kind}":
            return 1  # a row leaked through
        return await real_views(engine, tenant_context, pin)

    monkeypatch.setattr(module, "_refused", refused)
    monkeypatch.setattr(module, "_view_rows", views)
    report = await _check(inv, _digest(row))
    assert (report.ok, report.codes) == (False, (code,))


async def _foreign(inv: Inv) -> list[Any]:
    """The second tenant's earliest case that has members at its current revision."""
    return await inv.sql(
        "SELECT c.id, c.revision_no FROM spa.review_case c WHERE c.tenant_id = :t AND EXISTS "
        "(SELECT 1 FROM spa.case_payment p WHERE p.case_id = c.id "
        "AND p.revision_no = c.revision_no) ORDER BY c.created_at, c.id LIMIT 1",
        t=TENANT_B,
    )


# --- The worker's window and the probes' setup (R230-01) ----------------------------------


async def test_a_closed_window_refuses_before_the_first_lookup(
    inv: Inv, window: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spa.agent_check as module

    row = await _ac8(inv)
    statements: list[str] = []
    real = module._service

    async def service(conn: Any, tenant: UUID) -> None:
        statements.append("context")
        await real(conn, tenant)

    monkeypatch.setattr(module, "_service", service)
    await _window(inv, "CLOSED")
    report = await _check(inv, _digest(row), admission=Admission.NORMAL)
    assert (report.ok, report.codes, dict(report.counts)) == (False, ("window",), {})
    assert statements == []  # no context, role or data statement before admission


@pytest.mark.parametrize("step", ["_pinned_members", "_refused", "_view_rows", "_foreign_case"])
async def test_a_window_closing_after_qualification_fails_each_later_transaction(
    inv: Inv, window: None, monkeypatch: pytest.MonkeyPatch, step: str
) -> None:
    import spa.agent_check as module

    row = await _ac8(inv)
    real = getattr(module, step)

    async def closing(*args: Any, **kwargs: Any) -> Any:
        await _window(inv, "CLOSING")
        return await real(*args, **kwargs)

    monkeypatch.setattr(module, step, closing)
    report = await _check(inv, _digest(row), admission=Admission.NORMAL)
    assert (report.ok, report.codes) == (False, ("window",))


async def test_an_admitted_check_passes_while_the_window_is_open(inv: Inv, window: None) -> None:
    row = await _ac8(inv)
    report = await _check(inv, _digest(row), admission=Admission.NORMAL)
    assert report.ok and report.codes == CHECKS, report.line()


async def test_a_setup_failure_is_never_permission_denial_evidence(
    inv: Inv, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spa.agent_check as module

    row = await _ac8(inv)
    # The worker may not become this role: SET ROLE itself fails with 42501.
    monkeypatch.setattr(module, "AGENT_ROLE", "spa_migrator")
    report = await _check(inv, _digest(row))
    assert (report.ok, report.codes) == (False, ("setup",))


# --- The second tenant's real case (R230-03) ----------------------------------------------


async def test_the_second_tenant_check_pins_that_tenants_own_case(
    inv: Inv, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spa.agent_check as module

    row = await _ac8(inv)
    [b] = await _foreign(inv)
    seen: list[tuple[Any, Any, Any]] = []
    real = module._view_rows

    async def views(engine: Any, tenant_context: Any, pin: Any) -> int:
        n = await real(engine, tenant_context, pin)
        if tenant_context is not None and tenant_context.auth_mode is context.AuthMode.MEMBER:
            seen.append((tenant_context.tenant_id, pin, n))
        return n

    monkeypatch.setattr(module, "_view_rows", views)
    report = await _check(inv, _digest(row))
    assert report.ok, report.line()
    pin_b = (b.id, b.revision_no)
    # The second tenant sees its own case (the fixture is real), the first sees none of it.
    assert [(t, p) for t, p, _ in seen] == [(TENANT_B, pin_b), (TENANT_A, pin_b)]
    assert seen[0][2] > 0 and seen[1][2] == 0
    assert str(b.id) not in report.line()


async def test_a_missing_second_tenant_fixture_fails_the_check(inv: Inv) -> None:
    row = await _ac8(inv)
    report = await _check(inv, _digest(row), other=uuid4())  # a tenant with no case
    assert (report.ok, report.codes, dict(report.counts)) == (False, ("foreign_fixture",), {})


async def test_a_second_tenant_case_the_view_cannot_show_fails_as_a_missing_fixture(
    inv: Inv, monkeypatch: pytest.MonkeyPatch
) -> None:
    import spa.agent_check as module

    row = await _ac8(inv)
    real = module._view_rows

    async def views(engine: Any, tenant_context: Any, pin: Any) -> int:
        if tenant_context is not None and tenant_context.tenant_id == TENANT_B:
            return 0  # the control shows nothing: the negative would prove nothing
        return await real(engine, tenant_context, pin)

    monkeypatch.setattr(module, "_view_rows", views)
    report = await _check(inv, _digest(row))
    assert (report.ok, report.codes) == (False, ("foreign_fixture",))
