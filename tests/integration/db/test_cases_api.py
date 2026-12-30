"""Case reads and decisions through the real API, as ``spa_app`` (SPA-10, R88-04, R89-03).

Cases come from the real pipeline (ingest, normalize, resolve, detect, cases) on the
ingestion test database; people and tokens are minted locally, as in the sign-in tests.
"""

import asyncio
import base64
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import date
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from scripts.hosted.foreign_case import first_case
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.api.app import create_app
from spa.app.cases import CaseService
from spa.app.identity import IdentityService, Pseudonyms
from spa.app.rate_limit import StepUpLimiter
from spa.app.screening import CompanyResolver, Reason
from spa.db.auth_store import PostgresAuthStore
from spa.db.screening import PostgresCompanyStore
from tests.integration.db.case_env import (
    GATE,
    THREE,
    TWO_CASES,
    builder,
    cases,
    covered_world,
    line,
    published,
)
from tests.integration.db.ingest_env import (
    DATABASE,
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.people import (
    ADMIN,
    ANALYST,
    ANALYST_B,
    APPROVER,
    AUDITOR,
    CLERK,
    REVIEWER,
    seed_people,
)
from tests.integration.db.support import Cluster, connect, require_database
from tests.integration.db.test_auth_api import Person, assert_problem
from tests.tokens import DIRECTORY, OTHER_DIRECTORY, Issuer, verifier
from tests.unit.test_company_resolution import Registry

require_database()
pytestmark = pytest.mark.integration


@dataclass
class ApiEnv:
    """The duck-typed environment ``Person`` signs in through, on the ingestion database."""

    client: httpx.AsyncClient
    provider: Issuer
    cluster: Cluster
    data: Env

    async def sql(self, statement: str, **params: Any) -> list[Any]:
        return await self.data.sql(statement, **params)

    async def db_now(self) -> int:
        [row] = await self.sql("SELECT extract(epoch FROM clock_timestamp())::bigint AS n")
        return int(row.n)


class _Probe:
    async def check(self) -> None:
        return None


@pytest.fixture
async def api(env: Env) -> AsyncIterator[ApiEnv]:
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
                # These tests step up many times in seconds; limits are tested on their own.
                StepUpLimiter(burst=1_000, global_burst=1_000),
            )
        finally:
            await engine.dispose()

    app = create_app(
        probe,
        readiness_timeout_seconds=1,
        identity_provider=identity,
        case_provider=lambda service: CaseService(service, GATE),
    )
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield ApiEnv(client, provider, env.cluster, env)


async def signed_in(api: ApiEnv, oid: UUID, tenant: UUID = TENANT_A, ago: int = 5) -> Person:
    who = Person(api, oid, f"sid-{uuid4()}")  # type: ignore[arg-type]
    await who.sign_in(tenant, ago=ago)
    return who


async def decide(
    who: Person, case: Any, decision: str = "DUPLICATE_RECOVERY_REQUESTED",
    key: UUID | None = None, tenant: UUID = TENANT_A, **body: Any,
) -> httpx.Response:  # fmt: skip
    payload = {"decision": decision, "expected_version": case.version,
               "revision_no": case.revision_no, **body}  # fmt: skip
    return await who.env.client.post(
        f"/api/v1/cases/{case.id}/decisions",
        headers={**who.headers(tenant), "Idempotency-Key": str(key or uuid4())},
        json=payload,
    )


async def _covered(api: ApiEnv, lines: list[list[str]] = THREE) -> list[Any]:
    await covered_world(api.data, lines)
    result = await builder(api.data).run(TENANT_A)
    assert result.outcome.value == "SEALED", result
    return await cases(api.data)


async def test_an_analyst_lists_opens_decides_and_a_retry_replays(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    listed = await analyst.get("/api/v1/cases", TENANT_A)
    assert listed.status_code == 200, listed.text
    [item] = listed.json()["items"]
    assert (item["id"], item["status"], item["potential_exposure"], item["amount"]) == (
        str(case.id), "REVIEW_REQUIRED", "2500.00", "1250.00",
    )  # fmt: skip
    assert item["evidence_current"] is True
    opened = await analyst.get(f"/api/v1/cases/{case.id}", TENANT_A)
    assert opened.status_code == 200 and opened.json()["decisions_total"] == 0
    key = uuid4()
    first = await decide(analyst, case, key=key)
    assert first.status_code == 200, first.text
    body = first.json()
    assert (body["final"], body["replayed"], body["case"]["status"]) == (
        True, False, "CONFIRMED_BY_HUMAN",
    )  # fmt: skip
    again = await decide(analyst, case, key=key)
    assert again.status_code == 200 and again.json()["replayed"] is True
    assert again.json()["decision_id"] == body["decision_id"]
    [row] = await api.sql(
        "SELECT decision, actor_role, label_source, label_kind, case_version, revision_no "
        "FROM spa.review_decision"
    )
    assert tuple(row) == (
        "DUPLICATE_RECOVERY_REQUESTED", "assurance_analyst", "HUMAN_REVIEW",
        "WORKFLOW_DISPOSITION", 1, 1,
    )  # fmt: skip
    audits = await api.sql(
        "SELECT action, actor_kind, reason, before_state, after_state FROM spa.audit_event "
        "WHERE object_id = :c AND actor_kind = 'HUMAN'",
        c=case.id,
    )
    assert [tuple(a) for a in audits] == [
        ("case.decided", "HUMAN", "duplicate_recovery_requested", "REVIEW_REQUIRED",
         "CONFIRMED_BY_HUMAN"),
    ]  # fmt: skip


async def test_two_decisions_at_one_version_one_wins(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    one, two = await asyncio.gather(
        decide(analyst, case, "NOT_DUPLICATE"), decide(analyst, case, "CREDIT_CLEARED")
    )
    assert sorted([one.status_code, two.status_code]) == [200, 409]
    loser = one if one.status_code == 409 else two
    assert loser.json()["code"] in ("not_decidable", "conflict_version")
    assert len(await api.sql("SELECT 1 FROM spa.review_decision")) == 1
    refused = await api.sql(
        "SELECT reason FROM spa.audit_event WHERE action = 'case.decision_refused'"
    )
    assert len(refused) == 1


async def test_the_same_key_concurrently_has_one_effect(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    key = uuid4()
    one, two = await asyncio.gather(decide(analyst, case, key=key), decide(analyst, case, key=key))
    assert (one.status_code, two.status_code) == (200, 200)
    assert {one.json()["replayed"], two.json()["replayed"]} == {False, True}
    assert len(await api.sql("SELECT 1 FROM spa.review_decision")) == 1


async def test_a_key_reused_elsewhere_is_a_conflict_and_the_body_is_never_logged(
    api: ApiEnv, caplog: pytest.LogCaptureFixture
) -> None:
    first, second = await _covered(api, TWO_CASES)
    analyst = await signed_in(api, ANALYST)
    key = uuid4()
    assert (await decide(analyst, first, "BUDGET_HOLDER_QUERY", key=key)).status_code == 200
    with caplog.at_level(logging.INFO):
        reused = await decide(analyst, second, "NOT_DUPLICATE", key=key)
    assert_problem(reused, 409, "idempotency_conflict")
    # The server's own lines (the test client logs its request URL itself).
    server = " ".join(r.getMessage() for r in caplog.records if r.name.startswith("spa"))
    assert "idempotency_conflict" in server
    assert "NOT_DUPLICATE" not in server and str(second.id) not in server


async def test_a_query_keeps_the_case_open_and_moves_its_version_once(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    queried = await decide(analyst, case, "BUDGET_HOLDER_QUERY")
    assert queried.status_code == 200, queried.text
    after = queried.json()["case"]
    assert (queried.json()["final"], after["status"], after["version"]) == (
        False, "REVIEW_REQUIRED", 2,
    )  # fmt: skip
    stale = await decide(analyst, case, "NOT_DUPLICATE")  # still quotes version 1
    assert_problem(stale, 409, "conflict_version")


async def test_no_decision_lands_on_evidence_that_is_no_longer_current(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    await published(api.data, [line(1, "Late Ltd", "10.00", "03/02/2027")], date(2027, 2, 1))
    assert_problem(await decide(analyst, case), 409, "evidence_not_current")
    summary = await analyst.get("/api/v1/cases/summary", TENANT_A)
    assert summary.status_code == 200
    body = summary.json()
    assert (body["state"], body["potential_exposure"]) == ("STALE", None)
    assert body["historical"]["aggregate"] == "2500.00"


async def test_a_decision_needs_a_fresh_sign_in_and_the_permission(api: ApiEnv) -> None:
    [case] = await _covered(api)
    stale = await signed_in(api, ANALYST)
    # The fresh sign-in ages past 15 minutes; the session itself stays live.
    await api.sql(
        "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - interval '16 minutes' "
        "WHERE subject_oid = :s",
        s=ANALYST,
    )
    assert_problem(await decide(stale, case), 401, "step_up_required")
    for oid in (APPROVER, REVIEWER):
        reader = await signed_in(api, oid)
        assert (await reader.get(f"/api/v1/cases/{case.id}", TENANT_A)).status_code == 200
        assert_problem(await decide(reader, case), 403, "forbidden")
    clerk = await signed_in(api, CLERK)
    assert_problem(await clerk.get("/api/v1/cases", TENANT_A), 403, "forbidden")


async def test_auditors_have_no_case_access_yet(api: ApiEnv) -> None:
    [case] = await _covered(api)
    auditor = await signed_in(api, AUDITOR)
    for path in ("/api/v1/cases", "/api/v1/cases/summary", f"/api/v1/cases/{case.id}"):
        assert_problem(await auditor.get(path, TENANT_A), 403, "forbidden")


async def test_another_tenants_case_is_not_found(api: ApiEnv) -> None:
    [case] = await _covered(api)
    other = await signed_in(api, ANALYST_B, TENANT_B)
    assert_problem(await other.get(f"/api/v1/cases/{case.id}", TENANT_B), 404, "not_found")
    assert_problem(await decide(other, case, tenant=TENANT_B), 404, "not_found")
    assert (await other.get("/api/v1/cases", TENANT_B)).json()["items"] == []


async def test_identical_files_in_two_tenants_stay_separate(api: ApiEnv) -> None:
    # Both tenants load the same file: same supplier, references, amounts and dates. Each
    # sees only its own case, summary and search results, and a decision in one leaves the
    # other's identical case untouched.
    await covered_world(api.data, THREE)
    await covered_world(api.data, THREE, TENANT_B)
    for tenant in (TENANT_A, TENANT_B):
        assert (await builder(api.data).run(tenant)).outcome.value == "SEALED"
    rows = await api.sql("SELECT id, tenant_id, version, revision_no FROM spa.review_case")
    mine = {r.tenant_id: r for r in rows}
    assert set(mine) == {TENANT_A, TENANT_B}
    people = {
        TENANT_A: await signed_in(api, ANALYST),
        TENANT_B: await signed_in(api, ANALYST_B, TENANT_B),
    }
    for tenant, who in people.items():
        own = str(mine[tenant].id)
        listed = (await who.get("/api/v1/cases", tenant)).json()
        assert [i["id"] for i in listed["items"]] == [own] and listed["total"] == 1
        summary = (await who.get("/api/v1/cases/summary", tenant)).json()
        assert summary["counts"]["REVIEW_REQUIRED"] == 1, summary
        found = (await who.get("/api/v1/cases?q=Acme", tenant)).json()["items"]
        assert [i["id"] for i in found] == [own]
        other = next(str(r.id) for t, r in mine.items() if t != tenant)
        assert (await who.get(f"/api/v1/cases?q={other[:8]}", tenant)).json()["items"] == []
    response = await decide(people[TENANT_A], mine[TENANT_A])
    assert response.status_code == 200, response.text
    [b] = await api.sql(
        "SELECT status, version FROM spa.review_case WHERE tenant_id = :t", t=TENANT_B
    )
    assert (b.status, b.version) == ("REVIEW_REQUIRED", mine[TENANT_B].version)


async def test_case_reads_and_writes_by_id_also_name_the_tenant(api: ApiEnv) -> None:
    # Defence in depth beside row-level security: as a role that bypasses it, with tenant
    # B's context, none of these by-id statements reaches tenant A's case or decision.
    from spa.db import cases as store

    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    key = uuid4()
    assert (await decide(analyst, case, "BUDGET_HOLDER_QUERY", key=key)).status_code == 200
    [d] = await api.sql("SELECT id, actor_directory, actor_oid FROM spa.review_decision")
    [now] = await api.sql("SELECT version FROM spa.review_case WHERE id = :c", c=case.id)
    async with connect(api.cluster, "admin", database=DATABASE) as c, c.begin():
        await c.execute(text("SELECT set_config('app.tenant_id', :t, true)"), {"t": str(TENANT_B)})
        assert (await c.execute(store._LOCK_CASE, {"c": case.id})).first() is None
        assert (await c.execute(store._DECISION, {"d": d.id})).first() is None
        found = {"tid": d.actor_directory, "oid": d.actor_oid, "key": key}
        assert (await c.execute(store._FIND, found)).first() is None
        moved = {"c": case.id, "s": "DISMISSED_BY_HUMAN", "d": d.id, "v": now.version}
        assert (await c.execute(store._TRANSITION, moved)).rowcount == 0
        await c.rollback()


async def test_the_hosted_isolation_check_reads_one_case_of_a_tenant_as_the_migrator(
    api: ApiEnv,
) -> None:
    [case] = await _covered(api)
    async with connect(api.cluster, "spa_migrator", database=DATABASE) as connection:
        async with connection.begin():
            assert await first_case(connection, TENANT_A) == case.id
        async with connection.begin():
            assert await first_case(connection, TENANT_B) is None


async def test_summary_is_never_read_as_a_case_id_and_pages_are_bounded(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    summary = await analyst.get("/api/v1/cases/summary", TENANT_A)
    assert summary.status_code == 200, summary.text
    body = summary.json()
    assert (body["state"], body["coverage"], body["potential_exposure"]) == (
        "CURRENT", "COMPLETE", "2500.00",
    )  # fmt: skip
    assert body["counts"] == {"REVIEW_REQUIRED": 1}
    first = await analyst.get(f"/api/v1/cases/{case.id}/members", TENANT_A, params={"limit": 2})
    assert first.status_code == 200, first.text
    assert len(first.json()["items"]) == 2 and first.json()["next_cursor"]
    rest = await analyst.get(
        f"/api/v1/cases/{case.id}/members", TENANT_A,
        params={"limit": 2, "cursor": first.json()["next_cursor"]},
    )  # fmt: skip
    assert len(rest.json()["items"]) == 1 and rest.json()["next_cursor"] is None
    assert rest.json()["items"][0]["gross"] == "1250.00"
    flags = await analyst.get(f"/api/v1/cases/{case.id}/flags", TENANT_A)
    assert len(flags.json()["items"]) == 2
    too_many = await analyst.get(f"/api/v1/cases/{case.id}/flags", TENANT_A, params={"limit": 201})
    assert_problem(too_many, 422, "invalid_request")


def _cursor(*values: str) -> str:
    raw = json.dumps(list(values)).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


@pytest.mark.parametrize(
    ("path", "cursor"),
    [
        ("", _cursor("0", "abc", str(uuid4()))),  # exposure not a number
        ("", _cursor("0", "NaN", str(uuid4()))),
        ("", _cursor("0", "1" * 18 + ".00", str(uuid4()))),  # beyond the exposure bound
        ("", _cursor("0", "1.001", str(uuid4()))),  # not whole pennies
        ("", _cursor("0", "-1.00", str(uuid4()))),  # a case's exposure is never negative
        ("", _cursor("3", "1.00", str(uuid4()))),  # not a severity rank
        ("", _cursor("99999999999", "1.00", str(uuid4()))),
        ("/{case}/members", _cursor("not-a-uuid\u0000")),
        ("/{case}/members", _cursor(str(uuid4()))),  # the old ID-only member key
        ("/{case}/flags", _cursor("zz" * 32)),
    ],
    ids=[
        "text",
        "nan",
        "too_large",
        "fraction",
        "negative",
        "rank",
        "rank_overflow",
        "member",
        "member_id_only",
        "flag",
    ],
)
async def test_a_malformed_cursor_is_a_client_error_never_a_query(
    api: ApiEnv, path: str, cursor: str
) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    url = "/api/v1/cases" + path.format(case=case.id)
    assert_problem(await analyst.get(url, TENANT_A, params={"cursor": cursor}), 422,
                   "invalid_request")  # fmt: skip


@pytest.mark.parametrize("bad", [{"expected_version": "1"}, {"expected_version": True},
                                 {"revision_no": 1.0}, {"decision": "MAYBE"}])  # fmt: skip
async def test_a_decision_body_is_strict(api: ApiEnv, bad: dict[str, Any]) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    assert_problem(await decide(analyst, case, **bad), 422, "invalid_request")
    missing_key = await api.client.post(
        f"/api/v1/cases/{case.id}/decisions", headers=analyst.headers(TENANT_A),
        json={"decision": "NOT_DUPLICATE", "expected_version": 1, "revision_no": 1},
    )  # fmt: skip
    assert_problem(missing_key, 422, "invalid_request")


# --- The local slice end to end (the planning proof) ---


async def test_the_local_slice_end_to_end(api: ApiEnv) -> None:
    # Leeds-format months August 2026 to January 2027 through ingest, normalize, resolve,
    # detect and the case build; then an analyst with a fresh sign-in decides.
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    listed = (await analyst.get("/api/v1/cases", TENANT_A)).json()["items"]
    assert [i["status"] for i in listed] == ["REVIEW_REQUIRED"]
    opened = (await analyst.get(f"/api/v1/cases/{case.id}", TENANT_A)).json()
    decided = await decide(analyst, case, "DUPLICATE_RECOVERY_REQUESTED")
    assert decided.status_code == 200, decided.text
    assert decided.json()["case"]["status"] == "CONFIRMED_BY_HUMAN"
    [row] = await api.sql(
        "SELECT d.actor_role, d.label_source, d.label_kind, d.revision_no, b.generation "
        "FROM spa.review_decision d JOIN spa.case_build b ON b.id = d.build_id"
    )
    assert tuple(row) == ("assurance_analyst", "HUMAN_REVIEW", "WORKFLOW_DISPOSITION",
                          opened["case"]["revision_no"], 1)  # fmt: skip
    assert await api.sql(
        "SELECT 1 FROM spa.audit_event WHERE action = 'case.decided' AND object_id = :c", c=case.id
    )
    # A rerun changes nothing, and the decision stands.
    assert (await builder(api.data).run(TENANT_A)).outcome.value == "ALREADY_BUILT"
    [after] = await cases(api.data)
    assert (after.status, after.version) == ("CONFIRMED_BY_HUMAN", 2)
    other = await signed_in(api, ANALYST_B, TENANT_B)
    assert_problem(await other.get(f"/api/v1/cases/{case.id}", TENANT_B), 404, "not_found")


async def test_a_single_month_case_is_incomplete_and_never_decidable(api: ApiEnv) -> None:
    await published(api.data, THREE)
    assert (await builder(api.data).run(TENANT_A)).outcome.value == "SEALED"
    [case] = await cases(api.data)
    analyst = await signed_in(api, ANALYST)
    assert_problem(await decide(analyst, case), 409, "not_decidable")
    summary = (await analyst.get("/api/v1/cases/summary", TENANT_A)).json()
    assert (summary["coverage"], summary["counts"]) == ("PARTIAL", {"INCOMPLETE": 1})


# --- Review fixes: no false zero, foreseeable races as 409/503, history (final review) ---


async def _summary(api: ApiEnv) -> dict[str, Any]:
    analyst = await signed_in(api, ANALYST)
    response = await analyst.get("/api/v1/cases/summary", TENANT_A)
    assert response.status_code == 200, response.text
    return dict(response.json())


async def test_the_summary_splits_exposure_by_live_status(api: ApiEnv) -> None:
    [case] = await _covered(api)
    before = await _summary(api)
    assert (before["potential_exposure"], before["exposure_by_status"]) == (
        "2500.00", {"REVIEW_REQUIRED": "2500.00"},
    )  # fmt: skip
    analyst = await signed_in(api, ANALYST)
    assert (await decide(analyst, case, "NOT_DUPLICATE")).status_code == 200
    after = await _summary(api)
    # The sealed figure keeps every case found; the split follows each decision.
    assert (after["potential_exposure"], after["exposure_by_status"]) == (
        "2500.00", {"DISMISSED_BY_HUMAN": "2500.00"},
    )  # fmt: skip


async def test_the_summary_never_shows_missing_months_as_zero(api: ApiEnv) -> None:
    assert (await _summary(api))["state"] == "NONE"  # no build yet
    # An empty tenant: a sealed build with no months at all.
    assert (await builder(api.data).run(TENANT_A)).outcome.value == "SEALED"
    empty = await _summary(api)
    assert (empty["coverage"], empty["potential_exposure"]) == ("NO_TARGETS", None)
    assert empty["exposure_by_status"] == {}
    # One month, no pairs: complete over the months that exist (§15.4), so a real zero.
    await published(api.data, [line(1, "Quiet Supplier Ltd", "75.00", "10/09/2026")])
    assert (await builder(api.data).run(TENANT_A)).outcome.value == "SEALED"
    complete = await _summary(api)
    assert (complete["coverage"], complete["potential_exposure"]) == ("COMPLETE", "0.00")
    # A month that exists but isn't resolved: partial, so no zero is claimed.
    from tests.ingest_fixtures import csv_bytes
    from tests.integration.db.ingest_env import download

    pending = await api.data.ingestor(
        download(csv_bytes([line(1, "Late Ltd", "10.00", "03/10/2026")]))
    ).run(TENANT_A, date(2026, 10, 1))
    assert pending.manifest_id is not None
    assert (await builder(api.data).run(TENANT_A)).outcome.value == "SEALED"
    partial = await _summary(api)
    assert (partial["state"], partial["coverage"], partial["potential_exposure"]) == (
        "CURRENT", "PARTIAL", None,
    )  # fmt: skip
    assert partial["exposure_by_status"] == {}  # no split of a figure that isn't shown
    # Stale: the historical block says what the last seal covered, never a bare zero.
    assert (await api.data.normalizer().run(TENANT_A, pending.manifest_id)).ok
    stale = await _summary(api)
    assert stale["state"] == "STALE"
    assert stale["historical"]["coverage"] == "PARTIAL"
    assert stale["historical"].get("aggregate") is None


async def test_a_decision_during_a_build_is_refused_and_audited(api: ApiEnv) -> None:
    from tests.integration.db.test_cases_schema import ForgingStore

    [case] = await _covered(api)
    await published(api.data, [line(902, "Acme Widgets Ltd", "1250.00", "11/09/2026")],
                    date(2026, 11, 1))  # fmt: skip
    from tests.integration.db.case_env import redetect

    await redetect(api.data)
    open_build = ForgingStore(api.data, seal_ok=False)
    from spa.app.cases import CaseBuilder

    await CaseBuilder(open_build, GATE).run(TENANT_A)  # published, never sealed
    assert (await _summary(api))["state"] == "REBUILDING"
    analyst = await signed_in(api, ANALYST)
    assert_problem(await decide(analyst, case), 409, "evidence_not_current")
    assert await api.sql(
        "SELECT 1 FROM spa.audit_event WHERE action = 'case.decision_refused' "
        "AND reason = 'evidence_not_current'"
    )


async def test_a_lock_wait_past_the_limit_is_retry_later_not_a_server_error(api: ApiEnv) -> None:
    from spa.db.cases import case_lock_key

    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    async with connect(api.cluster, "admin", database=DATABASE) as holder, holder.begin():
        # A build transaction holding the tenant's case lock longer than the 2 s wait.
        await holder.execute(text("SELECT pg_advisory_xact_lock(:k)"),
                             {"k": case_lock_key(TENANT_A)})  # fmt: skip
        response = await decide(analyst, case)
    assert_problem(response, 503, "retry_later")
    assert await api.sql("SELECT 1 FROM spa.review_decision") == []


async def test_an_audit_failure_leaves_no_decision(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    await api.data.fail_audit("case.decided")
    from sqlalchemy.exc import DBAPIError

    # An internal failure: the in-process client re-raises it; nothing is committed.
    with pytest.raises(DBAPIError):
        await decide(analyst, case)
    assert await api.sql("SELECT 1 FROM spa.review_decision") == []
    [after] = await cases(api.data)
    assert (after.status, after.version) == ("REVIEW_REQUIRED", 1)


async def test_a_replay_needs_the_permission_still(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    key = uuid4()
    assert (await decide(analyst, case, "BUDGET_HOLDER_QUERY", key=key)).status_code == 200
    await api.sql(
        "UPDATE spa.membership SET revoked_at = clock_timestamp() "
        "WHERE subject_oid = :s AND role = 'assurance_analyst'",
        s=ANALYST,
    )
    try:
        replay = await decide(analyst, case, "BUDGET_HOLDER_QUERY", key=key)
        assert replay.status_code in (401, 403, 404) and replay.status_code != 200
    finally:
        await api.sql(
            "UPDATE spa.membership SET revoked_at = NULL WHERE subject_oid = :s", s=ANALYST
        )


# Review UI reads (SPA-11): member order, data source names, search and the organisation name.


async def test_members_list_the_original_first_then_copies_by_date_across_pages(
    api: ApiEnv,
) -> None:
    # Detection is by record, not by date: record 2 is paid last, so ID order or record
    # order would both be wrong here.
    lines = [
        line(1, "Acme Widgets Ltd", "1250.00", "02/09/2026"),
        line(2, "Acme Widgets Ltd", "1250.00", "08/09/2026"),
        line(3, "Acme Widgets Ltd", "1250.00", "05/09/2026"),
    ]
    [case] = await _covered(api, lines)
    analyst = await signed_in(api, ANALYST)
    seen: list[dict[str, Any]] = []
    cursor: str | None = None
    while True:
        params: dict[str, Any] = {"limit": 1, **({"cursor": cursor} if cursor else {})}
        page = await analyst.get(f"/api/v1/cases/{case.id}/members", TENANT_A, params=params)
        assert page.status_code == 200, page.text
        seen += page.json()["items"]
        cursor = page.json()["next_cursor"]
        if cursor is None:
            break
    assert [(m["role"], m["payment_date"]) for m in seen] == [
        ("ORIGINAL", "2026-09-02"), ("COPY", "2026-09-05"), ("COPY", "2026-09-08"),
    ]  # fmt: skip
    assert {(m["source"], m["source_name"]) for m in seen} == {
        ("leeds-spending", "Leeds City Council")
    }


async def test_members_show_the_linked_company_dated_on_each_payment(api: ApiEnv) -> None:
    # SPA-15: payments on 2, 5 and 8 September; the company existed from the 4th until
    # its dissolution on the 8th. Its current status (dissolved) is never backdated.
    [case] = await _covered(api)
    [supplier] = await api.sql(
        "SELECT id FROM spa.supplier WHERE tenant_id = :t AND origin_key = 'n:acme widgets ltd'",
        t=TENANT_A,
    )
    registry = Registry()
    registry.company(
        "01234567", "ACME WIDGETS LIMITED", "dissolved",
        incorporated=date(2026, 9, 4), dissolved=date(2026, 9, 8),
    )  # fmt: skip
    resolver = CompanyResolver(PostgresCompanyStore(api.data.worker), registry)

    async def yes(_: object) -> bool:
        return True

    assert (await resolver.verify(TENANT_A, supplier.id, "01234567", yes)).linked is not None
    analyst = await signed_in(api, ANALYST)
    url = f"/api/v1/cases/{case.id}/members"
    rows = (await analyst.get(url, TENANT_A)).json()["items"]
    assert [(m["payment_date"], m["company_on_payment_date"]) for m in rows] == [
        ("2026-09-02", "BEFORE_INCORPORATION"), ("2026-09-05", "EXISTED"),
        ("2026-09-08", "AFTER_DISSOLUTION"),
    ]  # fmt: skip
    assert {(m["company_number"], m["company_status"], m["company_link"]) for m in rows} == {
        ("01234567", "dissolved", "OPERATOR_CONFIRMED")
    }
    assert {m["company_incorporated_on"] for m in rows} == {"2026-09-04"}
    # Unlinked, the members carry no company at all.
    assert await resolver.unlink(TENANT_A, supplier.id) is not None
    rows = (await analyst.get(url, TENANT_A)).json()["items"]
    assert {(m["company_number"], m["company_on_payment_date"]) for m in rows} == {(None, None)}


async def test_a_confirmed_change_of_company_facts_moves_the_dated_status(api: ApiEnv) -> None:
    # Linked while active; a throttled re-check changes nothing shown; a confirmed
    # profile now dissolved on the 6th moves the 8 September payment to after dissolution.
    [case] = await _covered(api)
    [supplier] = await api.sql(
        "SELECT id FROM spa.supplier WHERE tenant_id = :t AND origin_key = 'n:acme widgets ltd'",
        t=TENANT_A,
    )
    registry = Registry()
    registry.company("01234567", "ACME WIDGETS LIMITED", incorporated=date(2026, 9, 1))
    resolver = CompanyResolver(PostgresCompanyStore(api.data.worker), registry)

    async def yes(_: object) -> bool:
        return True

    analyst = await signed_in(api, ANALYST)
    url = f"/api/v1/cases/{case.id}/members"

    async def shown() -> list[tuple[str, str | None, str | None]]:
        rows = (await analyst.get(url, TENANT_A)).json()["items"]
        return [
            (m["payment_date"], m["company_on_payment_date"], m["company_status"]) for m in rows
        ]

    assert (await resolver.verify(TENANT_A, supplier.id, "01234567", yes)).linked is not None
    before = [("2026-09-02", "EXISTED", "active"), ("2026-09-05", "EXISTED", "active"),
              ("2026-09-08", "EXISTED", "active")]  # fmt: skip
    assert await shown() == before
    registry.failure = Reason.CH_RATE_LIMITED
    failed = await resolver.verify(TENANT_A, supplier.id, "01234567", yes)
    assert failed.identity.reason is Reason.CH_RATE_LIMITED
    assert await shown() == before  # the last confirmed evidence, never a failed read
    registry.failure = None
    registry.company(
        "01234567", "ACME WIDGETS LIMITED", "dissolved",
        incorporated=date(2026, 9, 1), dissolved=date(2026, 9, 6),
    )  # fmt: skip
    changed = await resolver.verify(TENANT_A, supplier.id, "01234567", yes)
    assert changed.linked is not None and changed.linked.version == 2
    assert await shown() == [
        ("2026-09-02", "EXISTED", "dissolved"), ("2026-09-05", "EXISTED", "dissolved"),
        ("2026-09-08", "AFTER_DISSOLUTION", "dissolved"),
    ]  # fmt: skip
    # Both versions are kept.
    versions = await api.sql(
        "SELECT version FROM spa.supplier_company WHERE supplier_id = :s ORDER BY version",
        s=supplier.id,
    )
    assert [v.version for v in versions] == [1, 2]


async def test_cases_carry_their_data_sources_by_name(api: ApiEnv) -> None:
    [case] = await _covered(api)
    analyst = await signed_in(api, ANALYST)
    [item] = (await analyst.get("/api/v1/cases", TENANT_A)).json()["items"]
    assert item["sources"] == [{"code": "leeds-spending", "name": "Leeds City Council"}]
    detail = (await analyst.get(f"/api/v1/cases/{case.id}", TENANT_A)).json()
    assert detail["case"]["sources"] == item["sources"]


async def test_cases_are_searched_by_supplier_name_or_case_id_and_filtered_by_source(
    api: ApiEnv,
) -> None:
    acme, beta = sorted(await _covered(api, TWO_CASES), key=lambda c: c.exposure, reverse=True)
    analyst = await signed_in(api, ANALYST)

    async def found(**params: Any) -> list[str]:
        response = await analyst.get("/api/v1/cases", TENANT_A, params=params)
        assert response.status_code == 200, response.text
        return [i["id"] for i in response.json()["items"]]

    assert await found(q="gadgets") == [str(beta.id)]
    assert await found(q="  ACME widgets ") == [str(acme.id)]
    assert await found(q=str(beta.id)[:8]) == [str(beta.id)]
    assert await found(q=str(acme.id)) == [str(acme.id)]
    # LIKE wildcards are literal text, never patterns.
    assert await found(q="%") == []
    assert await found(q="_") == []
    assert sorted(await found(source="leeds-spending")) == sorted([str(acme.id), str(beta.id)])
    assert await found(source="kent-spending") == []
    assert await found(q="acme", source="leeds-spending") == [str(acme.id)]


@pytest.mark.parametrize(
    "params", [{"q": ""}, {"q": "   "}, {"q": "x" * 101}, {"source": "Leeds"}, {"source": ""}]
)
async def test_a_bad_search_or_source_is_a_client_error(
    api: ApiEnv, params: dict[str, str]
) -> None:
    await _covered(api)
    analyst = await signed_in(api, ANALYST)
    response = await analyst.get("/api/v1/cases", TENANT_A, params=params)
    assert response.status_code == 422, response.text


async def test_me_names_the_organisation_when_it_has_a_name(api: ApiEnv) -> None:
    analyst = await signed_in(api, ANALYST)
    assert (await analyst.get("/api/v1/me", TENANT_A)).json()["tenant_name"] is None
    await api.sql(
        "UPDATE spa.tenant SET display_name = 'Brackenford Assurance (demo)' WHERE id = :t",
        t=TENANT_A,
    )
    assert (await analyst.get("/api/v1/me", TENANT_A)).json()["tenant_name"] == (
        "Brackenford Assurance (demo)"
    )


async def test_cases_name_their_suppliers_and_the_summary_lists_the_evidence_sources(
    api: ApiEnv,
) -> None:
    await _covered(api, TWO_CASES)
    analyst = await signed_in(api, ANALYST)
    items = (await analyst.get("/api/v1/cases", TENANT_A)).json()["items"]
    assert sorted(i["suppliers"][0] for i in items) == ["Acme Widgets Ltd", "Beta Gadgets Ltd"]
    assert all(len(i["suppliers"]) == 1 for i in items)
    summary = (await analyst.get("/api/v1/cases/summary", TENANT_A)).json()
    assert summary["sources"] == [{"code": "leeds-spending", "name": "Leeds City Council"}]


async def test_me_lists_the_permissions_of_the_callers_roles(api: ApiEnv) -> None:
    # From the server's one permission table, so the UI keeps no role list of its own.
    expected = {
        ANALYST: ["case.decide", "case.read", "investigation.request", "invoice.read"],
        CLERK: ["invoice.read", "invoice.register"],
        ADMIN: ["audit.read", "membership.manage", "outbox.recover"],
    }
    for oid, permissions in expected.items():
        who = await signed_in(api, oid)
        assert (await who.get("/api/v1/me", TENANT_A)).json()["permissions"] == permissions


async def test_cases_page_by_offset_with_the_matching_total(api: ApiEnv) -> None:
    await _covered(api, TWO_CASES)
    analyst = await signed_in(api, ANALYST)
    pages = []
    for offset in (0, 1, 2):
        page = await analyst.get("/api/v1/cases", TENANT_A, params={"limit": 1, "offset": offset})
        assert page.status_code == 200, page.text
        pages.append(page.json())
    assert [len(p["items"]) for p in pages] == [1, 1, 0]
    assert [p["total"] for p in pages[:2]] == [2, 2]
    assert pages[0]["items"][0]["id"] != pages[1]["items"][0]["id"]
    # The order is the queue's: the offset pages read as one list.
    whole = (await analyst.get("/api/v1/cases", TENANT_A)).json()
    assert [p["items"][0]["id"] for p in pages[:2]] == [c["id"] for c in whole["items"]]
    assert whole["total"] == 2
    # A filter narrows the total too.
    none = (await analyst.get("/api/v1/cases", TENANT_A, params={"severity": "HIGH"})).json()
    assert (none["items"], none["total"]) == ([], 0)


async def test_a_cursor_with_an_offset_is_a_client_error(api: ApiEnv) -> None:
    await _covered(api, TWO_CASES)
    analyst = await signed_in(api, ANALYST)
    first = (await analyst.get("/api/v1/cases", TENANT_A, params={"limit": 1})).json()
    both = {"limit": 1, "cursor": first["next_cursor"], "offset": 1}
    assert_problem(
        await analyst.get("/api/v1/cases", TENANT_A, params=both), 422, "invalid_request"
    )
    paged = (
        await analyst.get(
            "/api/v1/cases", TENANT_A, params={"limit": 1, "cursor": first["next_cursor"]}
        )
    ).json()
    assert paged["total"] is None  # a cursor page counts nothing
