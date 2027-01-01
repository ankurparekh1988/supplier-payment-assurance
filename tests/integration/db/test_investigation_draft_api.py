"""The draft reader (AC10): ``GET /cases/{id}/investigation`` under ``spa_app``.

Each draft is published by the real worker path (claim, fenced steps, close, apply), then
read through the real API. Content is returned to anyone in the run's tenant who can see
the case and holds ``investigation.request``, for the current run, and while the case is
exactly as the draft was bound to it.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import date
from typing import Any
from uuid import UUID

import pytest

from spa.app.investigations import RunResult
from tests.integration.db.case_env import builder, decide, line, published, redetect
from tests.integration.db.case_file_env import Running, as_role, requested
from tests.integration.db.ingest_env import TENANT_A, TENANT_B, ingest_db  # noqa: F401
from tests.integration.db.people import (
    ANALYST,
    ANALYST_2,
    ANALYST_B,
    APPROVER,
    AUDITOR,
    seed_member,
)
from tests.integration.db.registry import DRAFT_PUBLISHED_POLICY
from tests.integration.db.support import require_database
from tests.integration.db.test_case_file_publication import Drafting, candidate, claimed
from tests.integration.db.test_investigations import Inv, built, inv  # noqa: F401
from tests.tokens import DIRECTORY

require_database()
pytestmark = pytest.mark.integration

NO_CONTENT = {"content": None, "current": None, "draft": None}


def _projection(r: Running, payment: UUID) -> dict[str, Any]:
    return {
        "claims": [
            {"id": "k1", "predicate": "case_status", "stance": "context", "target": "case",
             "sentence": f"Run {r.row.run_no}: the case status is review required.",
             "payments": []},
            {"id": "k2", "predicate": "no_credit", "stance": "context", "target": "members",
             "sentence": "No matching credit was found.", "payments": [str(payment)]},
        ],
        "reasoning": [{"code": "no_offsetting_credit", "claims": ["k2"],
                       "sentence": "No matching credit was found for this payment."}],
        "missing": [{"code": "invoice_reference", "label": "Invoice reference",
                     "payment": str(payment), "payments": [str(payment)]}],
        # As stored before items named their payments: read back with none.
        "next_steps": [{"code": "request_invoice", "label": "Request the invoice",
                        "payment": None}],
        "limitations": [{"code": "no_invoice_data", "label": "No invoice data"}],
    }  # fmt: skip


async def drafted(
    inv: Inv,  # noqa: F811
    case_id: UUID,
    oid: UUID = ANALYST,
) -> tuple[Running, dict[str, Any]]:
    """Request the case as ``oid`` and publish a draft for that run."""
    r = await requested(inv, case_id, oid)
    assert await inv.deliver(await inv.selected(case_id)) == ["done"]
    r = replace(r, row=await inv.row(case_id))
    assert r.row.state == "RUNNING"
    [member, *_] = await inv.sql(
        "SELECT payment_id FROM spa.case_payment WHERE case_id = :c", c=case_id
    )
    shown = _projection(r, member.payment_id)
    inv.runner = Drafting(r, draft=replace(candidate(r), **shown))
    assert await inv.deliver(await inv.selected(case_id)) == ["done"]
    assert (await inv.row(case_id)).state == "DRAFTED"
    return r, shown


async def read(inv: Inv, case_id: UUID, oid: UUID = ANALYST) -> dict[str, Any]:  # noqa: F811
    response = await inv.read(oid, case_id)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def shown_parts(body: dict[str, Any]) -> dict[str, Any]:
    return {k: body[k] for k in NO_CONTENT}


async def test_requester_sees_draft_content(inv: Inv) -> None:  # noqa: F811
    r, shown = await drafted(inv, inv.cases_a[0].id)
    body = await read(inv, r.row.case_id)
    assert (body["state"], body["run_no"], body["reason_code"]) == ("DRAFTED", 1, None)
    assert (body["content"], body["current"]) == ("available", True)
    generated_at = body["draft"].pop("generated_at")
    assert generated_at.startswith(str(date.today().year))
    # Exactly the projection: no manifest, registration, digest or validator code.
    steps = [{**shown["next_steps"][0], "payments": []}]
    assert body["draft"] == {
        "assessment": "undetermined", **shown, "next_steps": steps,
        "model": "gpt-5.4-mini-2026-03-17", "prompt_version": "dup-investigate/1",
        "revision_no": r.head.revision_no,
    }  # fmt: skip


async def test_a_colleague_reads_the_same_draft(inv: Inv) -> None:  # noqa: F811
    r, _ = await drafted(inv, inv.cases_a[0].id)
    mine, theirs = await read(inv, r.row.case_id), await read(inv, r.row.case_id, ANALYST_2)
    assert (theirs["content"], theirs["current"]) == ("available", True)
    assert theirs["draft"] == mine["draft"]
    # Who asked is "you" or "a colleague", never a name.
    assert (mine["requested_by_you"], theirs["requested_by_you"]) == (True, False)
    assert mine["requested_at"] == theirs["requested_at"] is not None
    assert not {"requester_oid", "requester_directory", "requested_by"} & theirs.keys()


async def test_a_reader_without_investigation_rights_sees_state_only(
    inv: Inv,  # noqa: F811
) -> None:
    r, _ = await drafted(inv, inv.cases_a[0].id)
    body = await read(inv, r.row.case_id, APPROVER)
    assert body["state"] == "DRAFTED"
    assert shown_parts(body) == {**NO_CONTENT, "content": "permission_required"}


async def test_after_a_colleagues_new_run_the_first_analyst_reads_it(
    inv: Inv,  # noqa: F811
) -> None:
    first, _ = await drafted(inv, inv.cases_a[0].id)
    second, _ = await drafted(inv, first.row.case_id, ANALYST_2)
    body = await read(inv, first.row.case_id)  # the first requester, no longer the requester
    assert (body["run_no"], body["content"], body["requested_by_you"]) == (
        second.row.run_no, "available", False,
    )  # fmt: skip
    assert body["draft"]["claims"][0]["sentence"].startswith("Run 2:")


async def test_another_tenant_gets_not_found(inv: Inv) -> None:  # noqa: F811
    r, _ = await drafted(inv, inv.cases_a[0].id)
    refused = await inv.read(ANALYST_B, r.row.case_id, TENANT_B)
    assert refused.status_code == 404
    assert "claims" not in refused.text


@asynccontextmanager
async def _approver_only(inv: Inv, oid: UUID) -> AsyncIterator[None]:  # noqa: F811
    """The person keeps ``case.read`` through another role but not ``investigation.request``."""
    await inv.sql("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o", o=oid)
    await seed_member(inv.cluster, oid, DIRECTORY, "ap_approver")
    try:
        yield
    finally:
        await inv.sql(
            "DELETE FROM spa.membership WHERE subject_oid = :o AND role = 'ap_approver'", o=oid
        )


async def test_requester_without_investigation_rights_sees_no_content(
    inv: Inv,  # noqa: F811
) -> None:
    r, _ = await drafted(inv, inv.cases_a[0].id)
    async with _approver_only(inv, ANALYST):
        body = await read(inv, r.row.case_id)
    assert body["state"] == "DRAFTED"
    assert shown_parts(body) == {**NO_CONTENT, "content": "permission_required"}


async def test_auditor_refused(inv: Inv) -> None:  # noqa: F811
    r, _ = await drafted(inv, inv.cases_a[0].id)
    refused = await inv.read(AUDITOR, r.row.case_id)
    assert refused.status_code == 403
    assert "draft" not in refused.json()


async def test_two_published_runs_return_only_the_current(inv: Inv) -> None:  # noqa: F811
    first, _ = await drafted(inv, inv.cases_a[0].id)
    second, _ = await drafted(inv, first.row.case_id)
    stored = await inv.sql("SELECT status FROM spa.case_file_draft")
    assert [d.status for d in stored] == ["PUBLISHED", "PUBLISHED"]
    body = await read(inv, first.row.case_id)
    assert (body["run_no"], body["content"]) == (second.row.run_no, "available")
    assert body["draft"]["claims"][0]["sentence"].startswith("Run 2:")


async def test_new_queued_run_hides_the_previous_draft(inv: Inv) -> None:  # noqa: F811
    r, _ = await drafted(inv, inv.cases_a[0].id)
    assert (await inv.request(ANALYST, r.row.case_id)).status_code == 202
    body = await read(inv, r.row.case_id)
    assert (body["state"], body["run_no"]) == ("QUEUED", 2)
    assert shown_parts(body) == NO_CONTENT


class _Failing:
    """A runner whose run ends without a draft."""

    async def run(self, *_: object) -> RunResult:
        return RunResult("INCOMPLETE", "model_unavailable")


async def test_failed_replacement_shows_the_failure(inv: Inv) -> None:  # noqa: F811
    r, _ = await drafted(inv, inv.cases_a[0].id)
    await claimed(inv, r.row.case_id)
    inv.runner = _Failing()
    assert await inv.deliver(await inv.selected(r.row.case_id)) == ["done"]
    body = await read(inv, r.row.case_id)
    assert (body["state"], body["reason_code"]) == ("INCOMPLETE", "model_unavailable")
    assert shown_parts(body) == NO_CONTENT


OUT_OF_DATE = {"content": "out_of_date", "current": False, "draft": None}


async def test_non_final_decision_after_publication_is_out_of_date_without_content(
    inv: Inv,  # noqa: F811
) -> None:
    r, _ = await drafted(inv, inv.cases_a[1].id)
    await decide(inv.data, r.row.case_id, "BUDGET_HOLDER_QUERY")
    [case] = await inv.sql(
        "SELECT status, revision_no FROM spa.review_case WHERE id = :c", c=r.row.case_id
    )
    assert (case.status, case.revision_no) == (r.head.status, r.head.revision_no)
    body = await read(inv, r.row.case_id)
    assert body["state"] == "DRAFTED"  # the run's outcome stands
    assert shown_parts(body) == OUT_OF_DATE


async def test_stale_is_distinct_from_not_requested(inv: Inv) -> None:  # noqa: F811
    never = await read(inv, inv.cases_a[2].id)
    assert (never["state"], never["run_no"]) == ("NOT_REQUESTED", 0)
    assert shown_parts(never) == NO_CONTENT
    r, _ = await drafted(inv, inv.cases_a[2].id)
    await decide(inv.data, r.row.case_id, "BUDGET_HOLDER_QUERY")
    stale = await read(inv, r.row.case_id)
    assert (stale["state"], stale["run_no"]) == ("DRAFTED", 1)
    assert shown_parts(stale) == OUT_OF_DATE


async def test_current_run_query_under_the_real_app_login(inv: Inv) -> None:  # noqa: F811
    from spa.db.investigations import PostgresInvestigations

    r, _ = await drafted(inv, inv.cases_a[0].id)
    async with as_role(inv, "spa_app", oid=ANALYST) as app:
        rows = PostgresInvestigations(app)
        found = await rows.by_case(r.row.case_id)
        assert found is not None
        draft = await rows.published_draft(found, r.rid)
        assert draft is not None and draft.current
        assert await rows.published_draft(found, UUID(int=1)) is None  # that run only
    async with as_role(inv, "spa_app", oid=ANALYST_2) as app:
        # A colleague in the same tenant reads the published row; the service decides who.
        assert await PostgresInvestigations(app).published_draft(found, r.rid) is not None


async def test_the_app_still_reads_published_drafts_only_and_by_classification(
    inv: Inv,  # noqa: F811
) -> None:
    # A SCREENING draft can't exist yet (the STANDARD-only check); the classification,
    # tenant and member policies that will guard one stay, beside the published-only rule.
    policies = await inv.sql(
        "SELECT policyname FROM pg_policies WHERE schemaname = 'spa' "
        "AND tablename = 'case_file_draft'"
    )
    names = {p.policyname for p in policies}
    assert DRAFT_PUBLISHED_POLICY[0] in names and "draft_requester_only" not in names
    assert {"tenant_isolation", "screening_restricted", "case_member_only"} <= names


async def test_head_change_after_publication_is_out_of_date_without_content(
    inv: Inv,  # noqa: F811
) -> None:
    acme = next(c.id for c in inv.cases_a if c.n == 3)
    r, _ = await drafted(inv, acme)
    october = [line(910, "Quiet Supplier Ltd", "75.00", "10/10/2026"),
               line(1, "Acme Widgets Ltd", "1250.00", "10/09/2026")]  # fmt: skip
    await published(inv.data, october, date(2026, 10, 1))
    await redetect(inv.data)
    assert (await builder(inv.data).run(TENANT_A)).outcome.value == "SEALED"
    [head] = await inv.sql("SELECT revision_no FROM spa.review_case WHERE id = :c", c=acme)
    assert head.revision_no == r.head.revision_no + 1
    assert shown_parts(await read(inv, acme)) == OUT_OF_DATE


async def test_rebuild_with_unchanged_revision_is_out_of_date_without_content(
    inv: Inv,  # noqa: F811
) -> None:
    r, _ = await drafted(inv, inv.cases_a[1].id)
    await published(inv.data, [line(911, "Quiet Supplier Ltd", "80.00", "11/11/2026")],
                    date(2026, 11, 1))  # fmt: skip
    await redetect(inv.data)
    assert (await builder(inv.data).run(TENANT_A)).outcome.value == "SEALED"
    [head] = await inv.sql(
        "SELECT status, revision_no, version FROM spa.review_case WHERE id = :c", c=r.row.case_id
    )
    # Only the build moved: nothing else tells the reader the evidence was rebuilt.
    assert (head.status, head.revision_no, head.version) == (
        r.head.status, r.head.revision_no, r.head.version,
    )  # fmt: skip
    assert shown_parts(await read(inv, r.row.case_id)) == OUT_OF_DATE
