"""SPA-20 AC1: screening cases read and decided through the real API, as ``spa_app``.

Cases come from a real screening run against a synthetic list on the ingestion test
database; people and tokens are minted locally, as in the case API tests.
"""

# The shared ``api`` fixture is imported, so test parameters redefine its name.
# ruff: noqa: F811

from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest

from tests.integration.db.ingest_env import (
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.people import (
    ADMIN,
    ANALYST,
    APPROVER,
    AUDITOR,
    CLERK,
    REVIEWER,
    REVIEWER_B,
)
from tests.integration.db.support import require_database
from tests.integration.db.test_auth_api import Person, assert_problem
from tests.integration.db.test_cases_api import ApiEnv, api, signed_in  # noqa: F401
from tests.integration.db.test_company_store import suppliers
from tests.integration.db.test_sanction_store import A_28, TRADING, loader, screener

require_database()
pytestmark = pytest.mark.integration

BASE = "/api/v1/cases/screening"


async def _cases(env: Env, tenant: UUID = TENANT_A) -> dict[str, UUID]:
    ids = await suppliers(env, [TRADING], tenant=tenant)
    if not (await env.sql("SELECT 1 FROM spa.sanction_load")):
        await loader(env).load(A_28, None)
    summary = await screener(env).screen(tenant, None)
    assert summary.new_cases == 1, summary
    return ids


async def _one(api: ApiEnv, who: Person, tenant: UUID = TENANT_A) -> dict[str, Any]:
    listed = await who.get(BASE, tenant)
    assert listed.status_code == 200, listed.text
    [item] = listed.json()["items"]
    return dict(item)


async def decide(
    who: Person, case: dict[str, Any], decision: str = "FALSE_POSITIVE",
    comment: str = "Different company: synthetic test", key: UUID | None = None,
    version: int | None = None, tenant: UUID = TENANT_A,
) -> httpx.Response:  # fmt: skip
    return await who.env.client.post(
        f"{BASE}/{case['id']}/decisions",
        headers={**who.headers(tenant), "Idempotency-Key": str(key or uuid4())},
        json={"decision": decision, "comment": comment,
              "expected_version": case["version"] if version is None else version},
    )  # fmt: skip


async def test_a_reviewer_reads_the_queue_and_the_evidence(api: ApiEnv) -> None:
    ids = await _cases(api.data)
    reviewer = await signed_in(api, REVIEWER)
    listed = await reviewer.get(BASE, TENANT_A)
    assert listed.status_code == 200 and listed.json()["total"] == 1
    item = await _one(api, reviewer)
    assert (item["supplier_id"], item["supplier"], item["subject_kind"], item["unique_id"]) == (
        str(ids[TRADING]), TRADING, "SUPPLIER", "SYN0001",
    )  # fmt: skip
    assert (item["result"], item["score"], item["status"], item["version"]) == (
        "POSSIBLE", "100.00", "OPEN", 1,
    )  # fmt: skip
    opened = await reviewer.get(f"{BASE}/{item['id']}", TENANT_A)
    assert opened.status_code == 200, opened.text
    body = opened.json()
    head = body["head"]
    assert head["matched_form"].startswith("SYNTHETIC SANCTIONED TRADING")
    assert (head["agreed"], head["designated_on"], head["entry_kind"]) == (
        [],
        "2022-03-01",
        "ENTITY",
    )
    assert head["list_generated_on"] == "2026-12-28" and head["load_sequence"] == 1
    assert body["paid_while_matched"] == {"payments": 1, "total": "1250.00", "since": "2022-03-01"}
    assert body["supplier_result"] == "POSSIBLE"
    assert {c["check"]: c["state"] for c in body["checks"]} == {
        "DIRECT": "COMPLETE", "IDENTITY": "NOT_SCREENED", "RELATED": "NOT_SCREENED",
    }  # fmt: skip
    assert (body["hits_total"], body["decisions_total"]) == (1, 0)
    decided = await reviewer.get(BASE, TENANT_A, params={"status": "CONFIRMED"})
    assert decided.json() == {"items": [], "total": 0}


@pytest.mark.parametrize("decision", ["CONFIRMED", "FALSE_POSITIVE"])
async def test_a_decision_is_recorded_once_and_a_retry_replays(api: ApiEnv, decision: str) -> None:
    await _cases(api.data)
    reviewer = await signed_in(api, REVIEWER)
    case = await _one(api, reviewer)
    key = uuid4()
    first = await decide(reviewer, case, decision, key=key)
    assert first.status_code == 200, first.text
    body = first.json()
    assert (body["replayed"], body["case"]["status"], body["decision"]["decision"]) == (
        False, decision, decision,
    )  # fmt: skip
    again = await decide(reviewer, case, decision, key=key)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["decision"]["id"] == body["decision"]["id"]
    rows = await api.sql(
        "SELECT d.decision, d.comment, d.case_version, d.hit_id = c.head_hit_id AS head, "
        "d.actor_role, d.actor_pseudonym LIKE 's1:%' AS pseudonymous, d.decided_at IS NOT NULL "
        "AS dated FROM spa.screening_decision d JOIN spa.screening_case c "
        "ON c.tenant_id = d.tenant_id AND c.id = d.case_id"
    )
    assert [tuple(r) for r in rows] == [
        (decision, "Different company: synthetic test", 1, True, "compliance_reviewer", True,
         True),
    ]  # fmt: skip
    # No audit event: the restricted row is the record.
    audits = await api.sql("SELECT count(*) FROM spa.audit_event WHERE object_id = :c",
                           c=UUID(case["id"]))  # fmt: skip
    assert audits[0][0] == 0
    # The result itself is untouched.
    results = await api.sql("SELECT result FROM spa.screening_result")
    assert [r[0] for r in results] == ["POSSIBLE"]
    shown = (await reviewer.get(f"{BASE}/{case['id']}", TENANT_A)).json()
    assert [d["comment"] for d in shown["decisions"]] == ["Different company: synthetic test"]


async def test_stale_versions_reused_keys_and_decided_cases_are_conflicts(api: ApiEnv) -> None:
    await _cases(api.data)
    reviewer = await signed_in(api, REVIEWER)
    case = await _one(api, reviewer)
    assert_problem(await decide(reviewer, case, version=2), 409, "conflict_version")
    key = uuid4()
    assert (await decide(reviewer, case, key=key)).status_code == 200
    reused = await decide(reviewer, case, "CONFIRMED", key=key)
    assert_problem(reused, 409, "idempotency_conflict")
    assert_problem(await decide(reviewer, case, "CONFIRMED"), 409, "not_decidable")
    assert len(await api.sql("SELECT 1 FROM spa.screening_decision")) == 1


@pytest.mark.parametrize("comment", ["", "   ", "x" * 2001])
async def test_a_comment_is_required(api: ApiEnv, comment: str) -> None:
    await _cases(api.data)
    reviewer = await signed_in(api, REVIEWER)
    refused = await decide(reviewer, await _one(api, reviewer), comment=comment)
    assert refused.status_code == 422
    assert not await api.sql("SELECT 1 FROM spa.screening_decision")


async def test_a_decision_needs_a_fresh_sign_in(api: ApiEnv) -> None:
    await _cases(api.data)
    reviewer = await signed_in(api, REVIEWER)
    case = await _one(api, reviewer)
    # The fresh sign-in ages past 15 minutes; the session itself stays live.
    await api.sql(
        "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - interval '16 minutes' "
        "WHERE subject_oid = :s",
        s=REVIEWER,
    )
    assert_problem(await decide(reviewer, case), 401, "step_up_required")
    assert (await reviewer.get(f"{BASE}/{case['id']}", TENANT_A)).status_code == 200
    assert not await api.sql("SELECT 1 FROM spa.screening_decision")


@pytest.mark.parametrize("oid", [CLERK, APPROVER, ANALYST, AUDITOR, ADMIN])
async def test_every_other_role_is_denied_reads_ids_counts_and_decisions(
    api: ApiEnv, oid: UUID
) -> None:
    await _cases(api.data)
    reviewer = await signed_in(api, REVIEWER)
    case = await _one(api, reviewer)
    other = await signed_in(api, oid)
    for path in (BASE, f"{BASE}/{case['id']}"):
        denied = await other.get(path, TENANT_A)
        assert denied.status_code == 403, (path, denied.text)
        assert case["id"] not in denied.text and TRADING not in denied.text
    refused = await decide(other, case)
    assert refused.status_code == 403
    assert not await api.sql("SELECT 1 FROM spa.screening_decision")


async def test_another_tenant_sees_only_its_own_cases(api: ApiEnv) -> None:
    await _cases(api.data)
    await _cases(api.data, TENANT_B)
    mine = await signed_in(api, REVIEWER)
    theirs = await signed_in(api, REVIEWER_B, TENANT_B)
    case = await _one(api, mine)
    other = await _one(api, theirs, TENANT_B)
    assert other["id"] != case["id"]
    for path in (f"{BASE}/{case['id']}",):
        assert (await theirs.get(path, TENANT_B)).status_code == 404
    refused = await decide(theirs, case, tenant=TENANT_B)
    assert refused.status_code == 404
    assert (await mine.get(f"{BASE}/{other['id']}", TENANT_A)).status_code == 404


async def test_the_screening_paths_never_reach_the_duplicate_case_routes(api: ApiEnv) -> None:
    await _cases(api.data)
    analyst = await signed_in(api, ANALYST)
    # The literal path is screening's own route, not a duplicate case id.
    assert (await analyst.get(BASE, TENANT_A)).status_code == 403
    reviewer = await signed_in(api, REVIEWER)
    case = await _one(api, reviewer)
    assert (await analyst.get(f"/api/v1/cases/{case['id']}", TENANT_A)).status_code == 404
