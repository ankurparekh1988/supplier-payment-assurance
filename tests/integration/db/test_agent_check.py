"""The one-time agent-check qualification (SPA-23 §14.1), on a real AC8-shaped investigation.

It qualifies exactly one terminal ``INCOMPLETE(agent_not_available)`` investigation in the
test tenant whose private subject digest matches, then reads that case as the agent and
proves the isolation around it. Its one line holds codes and counts only.
"""

# The fixtures are imported from the binding and investigation tests; each test names them.
# ruff: noqa: F811
import re
import unicodedata
from typing import Any
from uuid import UUID

import pytest

from spa.agent_check import CheckReport, agent_check, plain_name, subject_digest
from spa.db.agent_qualify import qualify
from tests.integration.db.agent_env import agent
from tests.integration.db.ingest_env import TENANT_A, TENANT_B, ingest_db  # noqa: F401
from tests.integration.db.support import require_database
from tests.integration.db.test_agent_binding import built  # noqa: F401
from tests.integration.db.test_agent_qualify import _ac8
from tests.integration.db.test_investigations import Inv, inv  # noqa: F401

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


async def _check(inv: Inv, subject: str, tenant: UUID = TENANT_A) -> CheckReport:
    async with agent(inv.data) as (engine, _):
        return await agent_check(engine, subject, qualify, tenant=tenant, other_tenant=TENANT_B)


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
        if leak == f"views:{kind}":
            return 1  # a row leaked through
        return await real_views(engine, tenant_context, pin)

    monkeypatch.setattr(module, "_refused", refused)
    monkeypatch.setattr(module, "_view_rows", views)
    report = await _check(inv, _digest(row))
    assert (report.ok, report.codes) == (False, (code,))
