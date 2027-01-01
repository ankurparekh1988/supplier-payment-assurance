"""Anomaly cases read and decided through the real API, as ``spa_app`` (SPA-16).

Cases come from the real pipeline (ingest, normalize, resolve, detect, anomalies) on the
ingestion test database; people and tokens are minted locally, as in the case API tests.
"""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.api.app import create_app
from spa.app.anomaly_cases import AnomalyCaseService
from spa.app.cases import CaseService
from spa.app.identity import IdentityService, Pseudonyms
from spa.app.investigations import InvestigationService
from spa.app.rate_limit import StepUpLimiter
from spa.db.auth_store import PostgresAuthStore
from spa.domain.anomaly_cases import Decision
from tests.integration.db.anomaly_env import (
    CARD_DAY,
    evaluated,
    link,
    profile,
    runner,
    search,
    states,
    supplier_of,
    unlink,
    world,
)
from tests.integration.db.anomaly_env import decide as decide_directly
from tests.integration.db.case_env import GATE, builder, line, loaded, redetect
from tests.integration.db.ingest_env import (
    DATABASE,
    SEPTEMBER,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.people import (
    ANALYST,
    ANALYST_B,
    APPROVER,
    AUDITOR,
    CLERK,
    REVIEWER,
    seed_people,
)
from tests.integration.db.support import require_database
from tests.integration.db.test_auth_api import Person, assert_problem
from tests.integration.db.test_cases_api import ApiEnv, _Probe, signed_in
from tests.tokens import DIRECTORY, OTHER_DIRECTORY, Issuer, verifier

require_database()
pytestmark = pytest.mark.integration

BASE = "/api/v1/cases/anomalies"


@pytest.fixture
async def api(env: Env) -> AsyncIterator[ApiEnv]:
    """The real app with case and investigation routes, on the ingestion database."""
    await seed_people(env.cluster)
    provider = Issuer()
    provider.add_key(DIRECTORY)
    provider.add_key(OTHER_DIRECTORY)

    @asynccontextmanager
    async def probe() -> AsyncIterator[_Probe]:
        yield _Probe()

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        engine = create_async_engine(env.cluster.url("spa_app", DATABASE), poolclass=NullPool)
        try:
            yield IdentityService(
                verifier(provider, DIRECTORY, OTHER_DIRECTORY),
                PostgresAuthStore(engine),
                Pseudonyms(b"k" * 40),
                StepUpLimiter(burst=1_000, global_burst=1_000),
            )
        finally:
            await engine.dispose()

    @asynccontextmanager
    async def investigations(service: IdentityService) -> AsyncIterator[InvestigationService]:
        yield InvestigationService(service, GATE)

    app = create_app(
        probe,
        readiness_timeout_seconds=1,
        identity_provider=identity,
        case_provider=lambda service: CaseService(service, GATE),
        investigation_provider=investigations,
        anomaly_provider=lambda service: AnomalyCaseService(service, GATE),
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield ApiEnv(client, provider, env.cluster, env)


async def decide(
    who: Person, case: dict[str, Any], decision: str = "NO_ISSUE", key: UUID | None = None,
    tenant: UUID = TENANT_A, version: int | None = None,
) -> httpx.Response:  # fmt: skip
    payload = {"decision": decision, "expected_version": version or case["version"]}
    return await who.env.client.post(
        f"{BASE}/{case['id']}/decisions",
        headers={**who.headers(tenant), "Idempotency-Key": str(key or uuid4())},
        json=payload,
    )


async def queue(who: Person, tenant: UUID = TENANT_A, **params: str) -> list[dict[str, Any]]:
    response = await who.env.client.get(BASE, headers=who.headers(tenant), params=params)
    assert response.status_code == 200, response.text
    items: list[dict[str, Any]] = response.json()["items"]
    return items


async def summary(api: ApiEnv) -> dict[str, Any]:
    analyst = await signed_in(api, ANALYST)
    response = await analyst.get("/api/v1/cases/summary", TENANT_A)
    assert response.status_code == 200, response.text
    return dict(response.json())


async def september(api: ApiEnv) -> tuple[Person, list[dict[str, Any]]]:
    """The default world, September evaluated; the analyst and the open queue."""
    manifests = await world(api.data)
    await evaluated(api.data, manifests[SEPTEMBER])
    analyst = await signed_in(api, ANALYST)
    return analyst, await queue(analyst)


async def every_month(api: ApiEnv) -> None:
    results = await runner(api.data).backlog(TENANT_A, 24)
    assert results and all(r.ok for r in results), results


async def test_an_analyst_reads_the_queue_and_the_evidence(api: ApiEnv) -> None:
    manifests = await world(api.data)
    acme = await supplier_of(api.data, "Acme Widgets Ltd")
    await link(api.data, acme, await profile(api.data, acme))
    await evaluated(api.data, manifests[SEPTEMBER])
    analyst = await signed_in(api, ANALYST)
    found = await queue(analyst)
    assert [(c["amount"], c["severity"], c["kinds"]) for c in found] == [
        ("6000.00", "MEDIUM", ["UNUSUAL_AMOUNT"]),
        ("-300.00", "LOW", ["UNMATCHED_CREDIT"]),
    ]
    assert all(c["evidence_current"] and c["exposure"] is None for c in found)
    assert await queue(analyst, kind="UNMATCHED_CREDIT") == found[1:]
    [run] = await api.sql("SELECT counts FROM spa.anomaly_run")
    gaps = {
        f"{k.split('.')[0]}.{k.split('.')[2]}": v for k, v in run.counts.items() if ".GAP." in k
    }
    page = await api.client.get(
        BASE, headers=analyst.headers(TENANT_A), params={"kind": "OFF_CYCLE"}
    )
    assert page.json()["gaps"] == gaps  # whatever the filters

    detail = (await analyst.get(f"{BASE}/{found[0]['id']}", TENANT_A)).json()
    rules = {r["kind"]: r for r in detail["rules"]}
    assert set(rules) == {"UNMATCHED_CREDIT", "POST_DISSOLUTION", "UNUSUAL_AMOUNT", "OFF_CYCLE"}
    amount = rules["UNUSUAL_AMOUNT"]
    assert (amount["verdict"], amount["evidence"]["as_of"], amount["evidence"]["history"]) == (
        "FLAGGED", "2026-09", "6",
    )  # fmt: skip
    assert Decimal(amount["evidence"]["median"]) == 100
    company = rules["POST_DISSOLUTION"]
    assert company["verdict"] == "CLEAR"
    assert {k: company["evidence"][k] for k in ("company", "status", "method")} == {
        "company": "01234567", "status": "active", "method": "OPERATOR_CONFIRMED",
    }  # fmt: skip
    assert company["evidence"]["checked_at"]
    credit = (await analyst.get(f"{BASE}/{found[1]['id']}", TENANT_A)).json()
    [unmatched] = [r for r in credit["rules"] if r["kind"] == "UNMATCHED_CREDIT"]
    assert (unmatched["verdict"], unmatched["evidence"]) == ("FLAGGED", {"candidates": "0"})


STATUS = {
    "NO_ISSUE": "DISMISSED_BY_HUMAN",
    "CREDIT_CLEARED": "DISMISSED_BY_HUMAN",
    "RECOVERY_REQUESTED": "CONFIRMED_BY_HUMAN",
}


@pytest.mark.parametrize("decision", [d.value for d in Decision])
async def test_a_decision_is_recorded_once_and_a_retry_replays(api: ApiEnv, decision: str) -> None:
    analyst, [acme, _] = await september(api)
    key = uuid4()
    first = await decide(analyst, acme, decision, key)
    assert first.status_code == 200, first.text
    again = await decide(analyst, acme, decision, key)
    assert again.status_code == 200 and again.json()["replayed"] is True
    body = first.json()
    status = STATUS.get(decision, "REVIEW_REQUIRED")
    assert (body["replayed"], body["final"], body["case"]["status"], body["case"]["version"]) == (
        False, decision != "BUDGET_HOLDER_QUERY", status, 2,
    )  # fmt: skip
    rows = await api.sql(
        "SELECT decision, case_version, head_run_id, digest FROM spa.anomaly_decision"
    )
    [case] = await api.sql(
        "SELECT head_run_id, digest FROM spa.anomaly_case WHERE id = :c", c=acme["id"]
    )
    assert [(r.decision, r.case_version, r.head_run_id, r.digest) for r in rows] == [
        (decision, 1, case.head_run_id, case.digest)
    ]


async def test_a_budget_holder_query_bumps_the_version_and_a_final_decision_follows(
    api: ApiEnv,
) -> None:
    analyst, [acme, _] = await september(api)
    query = await decide(analyst, acme, "BUDGET_HOLDER_QUERY")
    assert (query.json()["case"]["status"], query.json()["case"]["version"]) == (
        "REVIEW_REQUIRED", 2,
    )  # fmt: skip
    final = await decide(analyst, acme, "RECOVERY_REQUESTED", version=2)
    assert final.status_code == 200, final.text
    assert (final.json()["case"]["status"], final.json()["case"]["version"]) == (
        "CONFIRMED_BY_HUMAN", 3,
    )  # fmt: skip


async def test_stale_versions_reused_keys_decided_and_not_current_are_conflicts(
    api: ApiEnv,
) -> None:
    analyst, [acme, beta] = await september(api)
    assert_problem(await decide(analyst, acme, version=5), 409, "conflict_version")
    key = uuid4()
    assert (await decide(analyst, acme, key=key)).status_code == 200
    assert_problem(await decide(analyst, beta, key=key), 409, "idempotency_conflict")
    assert_problem(await decide(analyst, acme, version=2), 409, "not_decidable")
    await search(api.data, await supplier_of(api.data, "Beta Gadgets Ltd"))
    assert_problem(await decide(analyst, beta), 409, "evidence_not_current")
    refused = await api.sql(  # the audit log is append-only: earlier tests' rows remain
        "SELECT count(*) AS n FROM spa.audit_event WHERE action = 'case.decision_refused' "
        "AND object_type = 'anomaly_case' AND object_id IN (:a, :b)",
        a=UUID(acme["id"]),
        b=UUID(beta["id"]),
    )
    assert refused[0].n == 4


async def test_a_decision_needs_a_fresh_sign_in(api: ApiEnv) -> None:
    analyst, [acme, _] = await september(api)
    await api.sql(
        "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - interval '16 minutes' "
        "WHERE subject_oid = :s",
        s=ANALYST,
    )
    assert_problem(await decide(analyst, acme), 401, "step_up_required")


async def test_approver_and_reviewer_read_but_cannot_decide(api: ApiEnv) -> None:
    _, [acme, _] = await september(api)
    for oid in (APPROVER, REVIEWER):
        reader = await signed_in(api, oid)
        assert (await reader.get(f"{BASE}/{acme['id']}", TENANT_A)).status_code == 200
        assert_problem(await decide(reader, acme), 403, "forbidden")


async def test_clerk_and_auditor_are_forbidden(api: ApiEnv) -> None:
    _, [acme, _] = await september(api)
    for oid in (CLERK, AUDITOR):
        who = await signed_in(api, oid)
        for path in (BASE, f"{BASE}/{acme['id']}", "/api/v1/cases/summary"):
            assert_problem(await who.get(path, TENANT_A), 403, "forbidden")


async def test_another_tenants_case_is_not_found(api: ApiEnv) -> None:
    _, [acme, _] = await september(api)
    other = await signed_in(api, ANALYST_B, TENANT_B)
    assert_problem(await other.get(f"{BASE}/{acme['id']}", TENANT_B), 404, "not_found")
    assert_problem(await decide(other, acme, tenant=TENANT_B), 404, "not_found")
    assert await queue(other, TENANT_B) == []


async def test_an_investigation_request_on_an_anomaly_id_is_404(api: ApiEnv) -> None:
    analyst, [acme, _] = await september(api)
    response = await api.client.post(
        f"/api/v1/cases/{acme['id']}/investigation",
        headers={**analyst.headers(TENANT_A), "Idempotency-Key": str(uuid4())},
    )
    assert_problem(response, 404, "not_found")


DUPLICATE_FIELDS = (
    "state", "coverage", "potential_exposure", "label", "counts", "covered_targets",
    "gap_targets", "historical", "sources", "provenance", "exposure_by_status",
)  # fmt: skip


async def _dissolved_acme(api: ApiEnv) -> None:
    acme = await supplier_of(api.data, "Acme Widgets Ltd")
    await link(api.data, acme, await profile(api.data, acme, "dissolved", date(2026, 9, 1)))


async def test_the_summary_shows_two_separate_figures_and_no_total(api: ApiEnv) -> None:
    await world(api.data)
    await _dissolved_acme(api)
    assert (await builder(api.data).run(TENANT_A)).outcome.value == "SEALED"
    before = await summary(api)
    assert before["post_dissolution"]["current"] is False
    await every_month(api)
    after = await summary(api)
    assert {k: after[k] for k in DUPLICATE_FIELDS} == {k: before[k] for k in DUPLICATE_FIELDS}
    assert set(after) == {*DUPLICATE_FIELDS, "post_dissolution"}
    figure = after["post_dissolution"]
    assert {k: figure[k] for k in ("gross_value", "payments", "credit_unresolved", "current")} == {
        "gross_value": "6000.00", "payments": 1, "credit_unresolved": 0, "current": True,
    }  # fmt: skip
    assert "never added" in figure["label"]


async def test_the_post_dissolution_figure_is_not_current_when_a_target_lacks_a_current_run(
    api: ApiEnv,
) -> None:
    await september(api)  # September only: every other month lacks a run
    figure = (await summary(api))["post_dissolution"]
    assert (figure["current"], figure["gross_value"], figure["payments"]) == (False, None, None)


@pytest.mark.parametrize("change", ["link", "failed_recheck", "search_only"])
async def test_a_new_link_or_failed_recheck_blocks_decisions_and_hides_the_figure_before_a_rerun(
    api: ApiEnv, change: str
) -> None:
    await world(api.data)
    await _dissolved_acme(api)
    await every_month(api)
    analyst = await signed_in(api, ANALYST)
    [_, beta] = await queue(analyst)
    assert (await summary(api))["post_dissolution"]["current"] is True

    acme_id = await supplier_of(api.data, "Acme Widgets Ltd")
    if change == "link":
        quiet = await supplier_of(api.data, "Quiet Supplier Ltd")
        await link(api.data, quiet, await profile(api.data, quiet))
    elif change == "failed_recheck":
        await api.data.as_worker(
            "INSERT INTO spa.company_check (tenant_id, id, supplier_id, kind, outcome, "
            "rule_version, query, candidates, incomplete, restricted_class) VALUES (:t, :id, "
            ":s, 'PROFILE', 'CH_UNAVAILABLE', 'screen-name/1', '01234567', '[]', false, "
            "'STANDARD')",
            t=TENANT_A, id=uuid4(), s=acme_id,
        )  # fmt: skip
    else:
        await search(api.data, acme_id)
    hidden = (await summary(api))["post_dissolution"]
    assert (hidden["current"], hidden["gross_value"], hidden["payments"]) == (False, None, None)
    assert_problem(await decide(analyst, beta), 409, "evidence_not_current")
    assert all(not c["evidence_current"] for c in await queue(analyst))

    await every_month(api)
    assert (await summary(api))["post_dissolution"]["current"] is True
    [beta_now] = [c for c in await queue(analyst) if c["id"] == beta["id"]]
    assert beta_now["version"] == beta["version"]  # unchanged evidence keeps the version
    assert (await decide(analyst, beta_now)).status_code == 200


async def test_the_figure_is_gross_while_case_exposure_is_zero_after_a_matched_credit(
    api: ApiEnv,
) -> None:
    await world(
        api.data,
        [line(901, "Acme Widgets Ltd", "2000.00", "10/09/2026", "GOLF"),
         line(902, "Acme Widgets Ltd", "-2000.00", "20/09/2026", "HOTEL")],
    )  # fmt: skip
    await _dissolved_acme(api)
    await every_month(api)
    analyst = await signed_in(api, ANALYST)
    [case] = [c for c in await queue(analyst) if "POST_DISSOLUTION" in c["kinds"]]
    assert (case["amount"], case["exposure"], case["credit_unresolved"]) == (
        "2000.00", "0.00", False,
    )  # fmt: skip
    detail = (await analyst.get(f"{BASE}/{case['id']}", TENANT_A)).json()
    assert detail["reversal"] == "MATCHED" and detail["credit_id"] is not None
    figure = (await summary(api))["post_dissolution"]
    assert (figure["gross_value"], figure["payments"], figure["current"]) == ("2000.00", 1, True)


JANUARY = date(2027, 1, 1)


async def test_a_credit_published_after_the_anomaly_scope_stales_the_case_until_a_rerun(
    api: ApiEnv,
) -> None:
    # September's anomaly scope ends in December, its duplicate run's in January: a January
    # publication can reverse a 30 September payment.
    await world(api.data, [line(901, "Acme Widgets Ltd", "2000.00", "30/09/2026", "GOLF")])
    await _dissolved_acme(api)
    await every_month(api)
    analyst = await signed_in(api, ANALYST)
    [case] = [c for c in await queue(analyst) if "POST_DISSOLUTION" in c["kinds"]]
    assert (case["exposure"], case["evidence_current"]) == ("2000.00", True)

    await loaded(api.data, [
        line(100, "Quiet Supplier Ltd", "75.00", "05/01/2027", "Q100"),
        line(150, "Acme Widgets Ltd", "-2000.00", "15/10/2026", "HOTEL"),
    ], JANUARY)  # fmt: skip
    september_run = {s.period: s.state for s in await states(api.data)}[SEPTEMBER]
    assert september_run == "STALE"
    [stale] = [c for c in await queue(analyst) if c["id"] == case["id"]]
    assert stale["evidence_current"] is False
    assert_problem(await decide(analyst, stale), 409, "evidence_not_current")
    with pytest.raises(DBAPIError) as caught:
        await decide_directly(api.data, UUID(case["id"]), "NO_ISSUE")
    assert "current evidence" in str(caught.value)
    figure = (await summary(api))["post_dissolution"]
    assert (figure["current"], figure["gross_value"]) == (False, None)

    await redetect(api.data)
    await every_month(api)
    [now] = [c for c in await queue(analyst) if c["id"] == case["id"]]
    assert (now["exposure"], now["evidence_current"]) == ("0.00", True)
    detail = (await analyst.get(f"{BASE}/{case['id']}", TENANT_A)).json()
    assert detail["reversal"] == "MATCHED" and detail["credit_id"] is not None


async def test_a_superseded_case_shows_no_current_exposure_and_a_new_flag_reopens_it(
    api: ApiEnv,
) -> None:
    # On cycle and usual in amount: only the dissolution flags it.
    await world(api.data, [line(901, "Acme Widgets Ltd", "100.00", "07/09/2026", "GOLF")])
    acme = await supplier_of(api.data, "Acme Widgets Ltd")
    dissolved = await profile(api.data, acme, "dissolved", date(2026, 9, 1))
    await link(api.data, acme, dissolved)
    await every_month(api)
    analyst = await signed_in(api, ANALYST)
    [case] = await queue(analyst)
    assert (case["kinds"], case["exposure"]) == (["POST_DISSOLUTION"], "100.00")

    await unlink(api.data, acme, 2)
    await every_month(api)
    assert await queue(analyst) == []
    [gone] = await queue(analyst, status="SUPERSEDED")
    assert (gone["id"], gone["kinds"]) == (case["id"], ["POST_DISSOLUTION"])  # what flagged it
    assert (gone["exposure"], gone["credit_unresolved"]) == (None, False)
    detail = (await analyst.get(f"{BASE}/{case['id']}", TENANT_A)).json()
    assert detail["case"] == gone and detail["rules"] == [] and detail["history"] == []
    assert detail["decisions"] == []  # superseded, not decided
    assert_problem(await decide(analyst, gone), 409, "not_decidable")

    await link(api.data, acme, dissolved, version=3)
    await every_month(api)
    [back] = await queue(analyst)
    assert (back["id"], back["status"], back["exposure"]) == (
        case["id"], "REVIEW_REQUIRED", "100.00",
    )  # fmt: skip


async def test_the_detail_shows_the_dated_history_once_as_published_by_the_target(
    api: ApiEnv,
) -> None:
    analyst, [acme, beta] = await september(api)
    # A backdated Acme payment published in October was not known in September.
    await loaded(api.data, [
        line(1000, "Quiet Supplier Ltd", "75.00", "05/10/2026", "Q1000"),
        line(1001, "Acme Widgets Ltd", "120.00", "31/08/2026", "LATE"),
    ], date(2026, 10, 1))  # fmt: skip
    await redetect(api.data)
    await every_month(api)  # September re-runs with October in its scope
    detail = (await analyst.get(f"{BASE}/{acme['id']}", TENANT_A)).json()
    assert detail["case"]["evidence_current"] is True
    history = [(h["payment_date"], h["amount"], h["card_payment"]) for h in detail["history"]]
    card = f"2026-{CARD_DAY[3:]}-{CARD_DAY[:2]}"
    assert history == [
        (day, "100.00", day == card)
        for day in ("2026-06-17", "2026-06-29", card, "2026-07-27", "2026-08-10", "2026-08-24")
    ]
    rules = {r["kind"]: r["evidence"] for r in detail["rules"]}
    assert rules["UNUSUAL_AMOUNT"]["history"] == "6" and "payments" not in rules["UNUSUAL_AMOUNT"]
    assert acme["card_payment"] is False
    credit = (await analyst.get(f"{BASE}/{beta['id']}", TENANT_A)).json()
    assert credit["history"] == []  # Beta has no earlier payments


async def test_a_decision_writes_the_recovery_audit_event(api: ApiEnv) -> None:
    analyst, [acme, _] = await september(api)
    assert (await decide(analyst, acme)).status_code == 200
    [event] = await api.sql(
        "SELECT actor_kind, actor_pseudonym, action, object_type, object_id, outcome, reason, "
        "before_state, after_state FROM spa.audit_event WHERE object_type = 'anomaly_case' "
        "AND object_id = :c",
        c=UUID(acme["id"]),
    )
    assert (event.actor_kind, event.action, event.object_id, event.outcome, event.reason) == (
        "HUMAN", "case.decided", UUID(acme["id"]), "SUCCEEDED", "no_issue",
    )  # fmt: skip
    assert (event.before_state, event.after_state) == ("REVIEW_REQUIRED", "DISMISSED_BY_HUMAN")
    assert event.actor_pseudonym.startswith("s1:")
