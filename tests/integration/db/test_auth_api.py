"""Authentication through the real API on PostgreSQL 16, as the real ``spa_app`` login.

Tokens are minted locally (synthetic keys, no network). These tests prove the server's
rules; they are not evidence of the real Entra sign-in flow (A9), which is checked
separately with the identity provider itself.
"""

import asyncio
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from typing import Any
from uuid import UUID, uuid4

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.adapters.entra import issuer
from spa.api.app import create_app
from spa.api.auth import Service, TenantHeader, Token
from spa.app.authz import Permission
from spa.app.identity import IDLE_LIMIT, IdentityService, Pseudonyms
from spa.app.rate_limit import StepUpLimiter
from spa.db.auth_store import PostgresAuthStore
from tests.integration.db.support import (
    Cluster,
    connect,
    migrate,
    provision_database,
    recreate_database,
    require_database,
    run,
)
from tests.tokens import DIRECTORY, OTHER_DIRECTORY, Issuer, access_claims, id_claims, verifier

require_database()
pytestmark = pytest.mark.integration

DATABASE = "spa_auth_it"
TENANT_A = UUID("00000000-0000-4000-8000-0000000000a1")
TENANT_B = UUID("00000000-0000-4000-8000-0000000000b1")
ENGAGEMENT = UUID("30000000-0000-4000-8000-0000000000a1")
ANALYST = UUID("21000000-0000-4000-8000-000000000001")  # A analyst, B clerk
ADMIN = UUID("21000000-0000-4000-8000-000000000002")
CLERK = UUID("21000000-0000-4000-8000-000000000003")
AUDITOR = UUID("21000000-0000-4000-8000-000000000004")
REVIEWER = UUID("21000000-0000-4000-8000-000000000005")
ADMIN_B = UUID("21000000-0000-4000-8000-000000000006")
NOBODY = UUID("21000000-0000-4000-8000-000000000009")

_GRANTS = [
    (TENANT_A, ANALYST, "MEMBER", "assurance_analyst", None),
    (TENANT_B, ANALYST, "MEMBER", "ap_clerk", None),
    (TENANT_A, ADMIN, "MEMBER", "admin", None),
    (TENANT_A, CLERK, "MEMBER", "ap_clerk", None),
    (TENANT_A, AUDITOR, "AUDITOR", "auditor", ENGAGEMENT),
    (TENANT_A, REVIEWER, "MEMBER", "compliance_reviewer", None),
    (TENANT_B, ADMIN_B, "MEMBER", "admin", None),
]
KEY = b"k" * 40  # deliberately low-entropy test value


async def _seed(cluster: Cluster) -> None:
    async with connect(cluster, "admin", database=DATABASE) as admin, admin.begin():
        for tenant in (TENANT_A, TENANT_B):
            await admin.execute(
                text("INSERT INTO spa.tenant (id, status) VALUES (:t, 'ACTIVE')"), {"t": tenant}
            )
        await admin.execute(
            text(
                "INSERT INTO spa.engagement (id, tenant_id, period_start, period_end, "
                "record_classes) VALUES (:e, :t, '2026-01-01', '2026-03-31', ARRAY['payment'])"
            ),
            {"e": ENGAGEMENT, "t": TENANT_A},
        )
        for tenant, subject, kind, role, engagement in _GRANTS:
            await admin.execute(
                text(
                    "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
                    "VALUES (:t, :s, :k) ON CONFLICT DO NOTHING"
                ),
                {"t": tenant, "s": subject, "k": kind},
            )
            await admin.execute(
                text(
                    "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, "
                    "kind, role, engagement_id) VALUES (gen_random_uuid(), :t, :s, :d, :k, :r, :e)"
                ),
                {"t": tenant, "s": subject, "d": DIRECTORY, "k": kind, "r": role, "e": engagement},
            )


@pytest.fixture(scope="module")
def auth_db(cluster: Cluster) -> Iterator[str]:
    run(recreate_database(DATABASE))
    run(provision_database(cluster, DATABASE))
    result = migrate(cluster, "upgrade", "head", database=DATABASE)
    assert result.returncode == 0, result.stderr
    run(_seed(cluster))
    yield DATABASE


@dataclass
class Env:
    client: httpx.AsyncClient
    provider: Issuer
    cluster: Cluster

    async def sql(self, statement: str, **params: Any) -> list[Any]:
        async with connect(self.cluster, "admin", database=DATABASE) as admin, admin.begin():
            result = await admin.execute(text(statement), params)
            return list(result.all()) if result.returns_rows else []

    async def db_now(self) -> int:
        (now,) = (await self.sql("SELECT extract(epoch FROM clock_timestamp())::bigint"))[0]
        return int(now)


@dataclass
class Person:
    """One person's sign-in session, minting tokens the way Entra would."""

    env: Env
    oid: UUID
    sid: str
    tid: UUID = DIRECTORY
    signed_in_at: int | None = None  # this sign-in session's latest auth_time

    def _mine(self, overrides: dict[str, Any]) -> dict[str, Any]:
        own = {"oid": str(self.oid), "sid": self.sid, "tid": str(self.tid), "iss": issuer(self.tid)}
        return {**own, **overrides}

    def access(self, **overrides: Any) -> str:
        if self.signed_in_at is not None and "auth_time" not in overrides:
            # Like Entra: the marker of the latest sign-in, iat and nbf backdated ~300 s.
            overrides = {
                "auth_time": self.signed_in_at,
                "iat": self.signed_in_at - 299,
                "nbf": self.signed_in_at - 299,
                **overrides,
            }
        return self.env.provider.sign(access_claims(**self._mine(overrides)), tid=self.tid)

    def proof(self, nonce: str, auth_time: int, **overrides: Any) -> str:
        claims = id_claims(nonce, auth_time, **self._mine(overrides))
        return self.env.provider.sign(claims, tid=self.tid)

    def headers(self, tenant: UUID | str | None = None, token: str | None = None) -> dict[str, str]:
        values = {"Authorization": f"Bearer {token or self.access()}"}
        if tenant is not None:
            values["X-Tenant"] = str(tenant)
        return values

    async def challenge(self, tenant: UUID | None = None) -> str:
        response = await self.env.client.post(
            "/api/v1/step-up/challenge", headers=self.headers(tenant)
        )
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        return str(response.json()["nonce"])

    async def complete(
        self,
        nonce: str,
        auth_time: int,
        tenant: UUID | None = None,
        token: str | None = None,
        **overrides: Any,
    ) -> httpx.Response:
        if token is None:
            # The interactive sign-in also issues the access token that completes it.
            self.signed_in_at = auth_time
        return await self.env.client.post(
            "/api/v1/step-up/complete",
            headers=self.headers(tenant, token),
            json={"id_token": self.proof(nonce, auth_time, **overrides)},
        )

    async def sign_in(self, tenant: UUID | None = None, ago: int = 5) -> int:
        nonce = await self.challenge(tenant)
        auth_time = await self.env.db_now() - ago
        response = await self.complete(nonce, auth_time, tenant)
        assert response.status_code == 204, response.text
        return auth_time

    async def get(
        self, path: str, tenant: UUID | str | None = None, **kwargs: Any
    ) -> httpx.Response:
        return await self.env.client.get(path, headers=self.headers(tenant), **kwargs)


class _Probe:
    async def check(self) -> None:
        return None


def _app(cluster: Cluster, provider: Issuer, idle: timedelta | None = None) -> FastAPI:
    @asynccontextmanager
    async def probe() -> AsyncIterator[_Probe]:
        yield _Probe()

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        engine = create_async_engine(cluster.url("spa_app", DATABASE), poolclass=NullPool)
        try:
            yield IdentityService(
                verifier(provider, DIRECTORY, OTHER_DIRECTORY),
                PostgresAuthStore(engine),
                Pseudonyms(KEY),
                # These tests step up many times in seconds; limits are tested on their own.
                StepUpLimiter(burst=1_000, global_burst=1_000),
                idle=IDLE_LIMIT if idle is None else idle,
            )
        finally:
            await engine.dispose()

    app = create_app(probe, readiness_timeout_seconds=1, identity_provider=identity)

    # Registered only in this test app: production has no test route.
    @app.post("/test/sensitive")
    async def sensitive(
        service: Service, token: Token, tenant: TenantHeader = None
    ) -> dict[str, bool]:
        async with service.authorize(token, tenant, Permission.CASE_DECIDE):
            return {"ok": True}

    return app


@pytest.fixture
async def env(cluster: Cluster, auth_db: str) -> AsyncIterator[Env]:
    provider = Issuer()
    provider.add_key(DIRECTORY)
    provider.add_key(OTHER_DIRECTORY)
    app = _app(cluster, provider)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield Env(client, provider, cluster)


def person(env: Env, oid: UUID, tid: UUID = DIRECTORY) -> Person:
    return Person(env, oid, f"sid-{uuid4()}", tid)


async def new_clerk(env: Env) -> Person:
    """A clerk of tenant A nobody else uses, so their audit trail is theirs alone."""
    return person(env, await _member(env))


def assert_problem(response: httpx.Response, status: int, code: str) -> None:
    assert response.status_code == status, response.text
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == code


# --- Tokens and tenants ---


async def test_no_token_and_bad_tokens_are_generic_401s(env: Env) -> None:
    response = await env.client.get("/api/v1/me")
    assert_problem(response, 401, "unauthenticated")
    assert response.headers["www-authenticate"] == "Bearer"
    analyst = person(env, ANALYST)
    for token in ("garbage", analyst.access(aud="someone-else"), analyst.access(exp=1)):
        response = await env.client.get("/api/v1/me", headers={"Authorization": f"Bearer {token}"})
        assert_problem(response, 401, "unauthenticated")
        assert response.json() == {
            "type": "about:blank",
            "title": "Authentication required",
            "status": 401,
            "code": "unauthenticated",
        }


async def test_without_a_session_requests_need_reauthentication(env: Env) -> None:
    response = await person(env, CLERK).get("/api/v1/me")
    assert_problem(response, 401, "reauth_required")


async def test_the_step_up_flow_starts_a_session_and_reveals_no_identifiers(env: Env) -> None:
    clerk = await new_clerk(env)
    await clerk.sign_in()
    response = await clerk.get("/api/v1/me")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["tenant_id"] == str(TENANT_A) and body["roles"] == ["ap_clerk"]
    assert body["engagement"] is None and body["fresh_auth_at"]
    assert body["idle_minutes"] == 15
    assert str(clerk.oid) not in response.text and clerk.sid not in response.text
    events = await env.sql(
        "SELECT action, actor_pseudonym FROM spa.audit_event WHERE tenant_id = :t "
        "AND actor_pseudonym = :p ORDER BY occurred_at",
        t=TENANT_A,
        p=Pseudonyms(KEY).of(_identity(clerk)),
    )
    assert [a for a, _ in events] == ["session.started", "step_up.completed"]


def _identity(p: Person) -> Any:
    from spa.app.authz import HumanIdentity

    return HumanIdentity(p.oid, p.tid, p.sid)


@pytest.mark.parametrize(
    "header",
    [str(TENANT_B), "not-a-uuid", str(uuid4()), ""],
    # Stable IDs: CI checks each collected test ran once, by ID, across its jobs.
    ids=["foreign", "malformed", "unknown", "empty"],
)
async def test_a_foreign_unknown_or_malformed_tenant_is_not_found(env: Env, header: str) -> None:
    clerk = person(env, CLERK)
    await clerk.sign_in()
    assert_problem(await clerk.get("/api/v1/me", tenant=header), 404, "not_found")


async def test_an_administrator_of_one_tenant_gets_nothing_in_another(env: Env) -> None:
    # Administration is per tenant: tenant A's administrator naming B is not found, with
    # no hint that B exists, for their own reads and for B's audit log alike.
    admin = person(env, ADMIN)
    await admin.sign_in()
    assert (await admin.get("/api/v1/audit-events")).status_code == 200
    for path in ("/api/v1/me", "/api/v1/audit-events"):
        assert_problem(await admin.get(path, tenant=str(TENANT_B)), 404, "not_found")


async def test_several_tenants_need_a_choice_and_each_has_its_own_session(env: Env) -> None:
    analyst = person(env, ANALYST)
    response = await env.client.post("/api/v1/step-up/challenge", headers=analyst.headers())
    assert_problem(response, 400, "tenant_required")
    await analyst.sign_in(TENANT_A)
    assert (await analyst.get("/api/v1/me", tenant=TENANT_A)).json()["roles"] == [
        "assurance_analyst"
    ]
    assert_problem(await analyst.get("/api/v1/me", tenant=TENANT_B), 401, "reauth_required")
    await analyst.sign_in(TENANT_B)
    assert (await analyst.get("/api/v1/me", tenant=TENANT_B)).json()["roles"] == ["ap_clerk"]


async def test_an_unknown_subject_or_another_directory_has_no_access(env: Env) -> None:
    for stranger in (person(env, NOBODY), person(env, ANALYST, tid=OTHER_DIRECTORY)):
        response = await env.client.post("/api/v1/step-up/challenge", headers=stranger.headers())
        assert_problem(response, 403, "forbidden")


async def test_subjects_and_roles_from_the_request_are_ignored(env: Env) -> None:
    clerk = person(env, CLERK)
    await clerk.sign_in()
    response = await env.client.get(
        "/api/v1/me",
        params={"oid": str(ADMIN), "role": "admin"},
        headers={**clerk.headers(), "X-Subject": str(ADMIN), "X-Roles": "admin"},
    )
    assert response.json()["roles"] == ["ap_clerk"]
    assert_problem(
        await clerk.get("/api/v1/audit-events", params={"role": "admin"}), 403, "forbidden"
    )


# --- Audit read ---


@pytest.mark.parametrize("oid", [CLERK, ANALYST, AUDITOR, REVIEWER])
async def test_only_admins_read_the_audit_log(env: Env, oid: UUID) -> None:
    caller = person(env, oid)
    await caller.sign_in(TENANT_A)
    assert_problem(await caller.get("/api/v1/audit-events", tenant=TENANT_A), 403, "forbidden")


async def test_admins_read_their_own_tenant_only_in_stable_pages(env: Env) -> None:
    admin_b = person(env, ADMIN_B)
    await admin_b.sign_in()  # writes tenant B events
    admin = person(env, ADMIN)
    await admin.sign_in()
    first = (await admin.get("/api/v1/audit-events", params={"limit": 1})).json()["items"]
    assert len(first) == 1
    after = {"after_occurred_at": first[0]["occurred_at"], "after_id": first[0]["id"]}
    rest = (await admin.get("/api/v1/audit-events", params={"limit": 100, **after})).json()
    ids = [first[0]["id"]] + [e["id"] for e in rest["items"]]
    assert len(ids) == len(set(ids))
    in_b = {
        str(i)
        for (i,) in await env.sql("SELECT id FROM spa.audit_event WHERE tenant_id = :b", b=TENANT_B)
    }
    assert in_b and not in_b & set(ids)
    item = rest["items"][-1]
    assert set(item) == {
        "id",
        "occurred_at",
        "actor_kind",
        "actor_pseudonym",
        "action",
        "object_type",
        "object_id",
        "outcome",
        "reason",
    }
    for limit in (0, 101):
        assert (await admin.get("/api/v1/audit-events", params={"limit": limit})).status_code == 422
    half = await admin.get("/api/v1/audit-events", params={"after_id": first[0]["id"]})
    assert half.status_code == 422


# --- Sessions and replay ---


async def test_an_idle_session_expires_and_the_same_proof_cannot_revive_it(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce = await clerk.challenge()
    auth_time = await env.db_now() - 5
    assert (await clerk.complete(nonce, auth_time)).status_code == 204
    await env.sql(
        "UPDATE spa.user_session SET last_seen_at = last_seen_at - interval '16 minutes' "
        "WHERE sid = :s",
        s=clerk.sid,
    )
    assert_problem(await clerk.get("/api/v1/me"), 401, "reauth_required")
    assert_problem(await clerk.get("/api/v1/me"), 401, "reauth_required")  # still expired
    # Replaying the consumed proof, or the same sign-in under a new challenge, fails.
    assert_problem(await clerk.complete(nonce, auth_time), 401, "unauthenticated")
    again = await clerk.challenge()
    assert_problem(await clerk.complete(again, auth_time), 401, "unauthenticated")
    # Only a strictly newer sign-in renews it.
    newer = await clerk.challenge()
    assert (await clerk.complete(newer, auth_time + 1)).status_code == 204
    assert (await clerk.get("/api/v1/me")).status_code == 200
    actions = [
        a
        for (a,) in await env.sql(
            "SELECT action FROM spa.audit_event WHERE actor_pseudonym = :p ORDER BY occurred_at",
            p=Pseudonyms(KEY).of(_identity(clerk)),
        )
    ]
    assert actions == [
        "session.started",
        "step_up.completed",
        "session.renewed",
        "step_up.completed",
    ]


async def test_the_idle_limit_is_the_services_setting_and_me_reports_it(
    cluster: Cluster, auth_db: str
) -> None:
    provider = Issuer()
    provider.add_key(DIRECTORY)
    app = _app(cluster, provider, idle=timedelta(minutes=5))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            env = Env(client, provider, cluster)
            clerk = await new_clerk(env)
            await clerk.sign_in()
            me = await clerk.get("/api/v1/me")
            assert me.status_code == 200 and me.json()["idle_minutes"] == 5
            await env.sql(
                "UPDATE spa.user_session SET last_seen_at = clock_timestamp() - "
                "interval '4 minutes' WHERE sid = :s",
                s=clerk.sid,
            )
            assert (await clerk.get("/api/v1/me")).status_code == 200  # touched again
            await env.sql(
                "UPDATE spa.user_session SET last_seen_at = clock_timestamp() - "
                "interval '6 minutes' WHERE sid = :s",
                s=clerk.sid,
            )
            assert_problem(await clerk.get("/api/v1/me"), 401, "reauth_required")


async def test_a_real_shaped_token_with_backdated_iat_uses_the_session(env: Env) -> None:
    clerk = await new_clerk(env)
    auth_time = await clerk.sign_in()  # access iat and nbf are 299 s before auth_time
    assert (await clerk.get("/api/v1/me")).status_code == 200
    exact = clerk.access(iat=auth_time - 300, nbf=auth_time - 300)
    response = await env.client.get("/api/v1/me", headers=clerk.headers(token=exact))
    assert response.status_code == 200


async def test_a_token_from_an_older_sign_in_cannot_use_the_session(env: Env) -> None:
    clerk = await new_clerk(env)
    auth_time = await clerk.sign_in()
    await env.sql(
        "UPDATE spa.user_session SET last_seen_at = clock_timestamp() - "
        "interval '1 minute' WHERE sid = :s",
        s=clerk.sid,
    )
    (before,) = (
        await env.sql("SELECT last_seen_at FROM spa.user_session WHERE sid = :s", s=clerk.sid)
    )[0]
    # One second older marker, even with a brand-new iat: refused, and nothing touched.
    older = clerk.access(auth_time=auth_time - 1, iat=auth_time + 30, nbf=auth_time + 30)
    response = await env.client.get("/api/v1/me", headers=clerk.headers(token=older))
    assert_problem(response, 401, "reauth_required")
    (after,) = (
        await env.sql("SELECT last_seen_at FROM spa.user_session WHERE sid = :s", s=clerk.sid)
    )[0]
    assert after == before
    equal = clerk.access(auth_time=auth_time)
    assert (
        await env.client.get("/api/v1/me", headers=clerk.headers(token=equal))
    ).status_code == 200


async def test_a_later_marker_never_moves_freshness_or_revives_a_session(env: Env) -> None:
    clerk = await new_clerk(env)
    auth_time = await clerk.sign_in()
    (fresh,) = (
        await env.sql("SELECT fresh_auth_at FROM spa.user_session WHERE sid = :s", s=clerk.sid)
    )[0]
    later = clerk.access(auth_time=auth_time + 50)  # a later sign-in, within the clock limit
    assert (
        await env.client.get("/api/v1/me", headers=clerk.headers(token=later))
    ).status_code == 200
    (unchanged,) = (
        await env.sql("SELECT fresh_auth_at FROM spa.user_session WHERE sid = :s", s=clerk.sid)
    )[0]
    assert unchanged == fresh
    # Sensitive actions still look only at the stored, step-up-derived freshness.
    await env.sql(
        "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - "
        "interval '16 minutes' WHERE sid = :s",
        s=clerk.sid,
    )
    analyst = await _analyst(env)
    stale_fresh = analyst.access(auth_time=(await env.db_now()))
    await env.sql(
        "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - "
        "interval '16 minutes' WHERE sid = :s",
        s=analyst.sid,
    )
    response = await env.client.post("/test/sensitive", headers=analyst.headers(token=stale_fresh))
    assert_problem(response, 401, "step_up_required")
    # An expired session isn't revived by a later marker either.
    await env.sql(
        "UPDATE spa.user_session SET last_seen_at = last_seen_at - "
        "interval '16 minutes' WHERE sid = :s",
        s=clerk.sid,
    )
    response = await env.client.get("/api/v1/me", headers=clerk.headers(token=later))
    assert_problem(response, 401, "reauth_required")


async def _analyst(env: Env) -> Person:
    subject = uuid4()
    await env.sql(
        "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
        "VALUES (:t, :s, 'MEMBER')",
        t=TENANT_A,
        s=subject,
    )
    await env.sql(
        "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, "
        "role) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', 'assurance_analyst')",
        t=TENANT_A,
        s=subject,
        d=DIRECTORY,
    )
    analyst = person(env, subject)
    await analyst.sign_in()
    return analyst


async def test_completion_needs_matching_access_and_id_markers(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce = await clerk.challenge()
    auth_time = await env.db_now() - 5
    mismatched = clerk.access(auth_time=auth_time - 30)
    response = await clerk.complete(nonce, auth_time, token=mismatched)
    assert_problem(response, 401, "unauthenticated")
    # Refused before anything was consumed: the matching pair still completes once.
    assert (await clerk.complete(nonce, auth_time)).status_code == 204


@pytest.mark.parametrize(
    ("offset", "why"),
    [
        (-6 * 60, "older than five minutes"),
        (120, "in the future"),
        (-200, "before the challenge was issued"),
    ],
)
async def test_a_stale_future_or_premature_sign_in_is_refused(
    env: Env, offset: int, why: str
) -> None:
    clerk = person(env, CLERK)
    nonce = await clerk.challenge()
    if why == "before the challenge was issued":
        await env.sql(
            "UPDATE spa.step_up_challenge SET issued_at = issued_at - interval '30 seconds', "
            "expires_at = expires_at - interval '30 seconds' WHERE sid = :s",
            s=clerk.sid,
        )
        offset = -100  # within five minutes, but more than 60 s before issue
    response = await clerk.complete(nonce, await env.db_now() + offset)
    assert_problem(response, 401, "unauthenticated")


async def test_proofs_must_match_the_challenge_and_the_sign_in(env: Env) -> None:
    clerk = person(env, CLERK)
    now = await env.db_now()
    nonce = await clerk.challenge()
    cases: list[dict[str, Any]] = [
        {"nonce": "wrong"},
        {"sid": "another-sign-in"},
        {"aud": "a0000000-0000-4000-8000-0000000000a1"},  # an access-token audience
        {"oid": str(ADMIN)},
    ]
    for change in cases:
        override = dict(change)
        proof_nonce = override.pop("nonce", nonce)
        response = await clerk.complete(proof_nonce, now - 5, **override)
        assert_problem(response, 401, "unauthenticated")
    # None of those consumed the challenge; the right proof still works once.
    assert (await clerk.complete(nonce, now - 5)).status_code == 204
    assert_problem(await clerk.complete(nonce, now - 4), 401, "unauthenticated")


async def _sign_in_nonce(env: Env) -> str:
    response = await env.client.post("/api/v1/sign-in/nonce")
    assert response.status_code == 200, response.text
    return str(response.json()["nonce"])


async def test_one_sign_in_starts_the_session_once(env: Env) -> None:
    # The nonce is issued before anyone signs in, so one trip to Microsoft carries it.
    clerk = await new_clerk(env)
    nonce, now = await _sign_in_nonce(env), await env.db_now()
    assert (await clerk.complete(nonce, now)).status_code == 204
    me = await clerk.get("/api/v1/me")
    assert me.status_code == 200 and me.json()["fresh_auth_at"]
    events = await env.sql(
        "SELECT action, reason FROM spa.audit_event WHERE actor_pseudonym = :p "
        "ORDER BY occurred_at",
        p=Pseudonyms(KEY).of(_identity(clerk)),
    )
    assert [tuple(e) for e in events] == [("session.started", None), ("step_up.completed", None)]
    # The same proof again, even with its still valid nonce, never restarts or extends it.
    assert_problem(await clerk.complete(nonce, now), 401, "unauthenticated")


async def test_concurrent_sign_in_completion_has_exactly_one_winner(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce, now = await _sign_in_nonce(env), await env.db_now()
    results = await asyncio.gather(*(clerk.complete(nonce, now) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [204, 401, 401, 401]


async def _sessions(env: Env, who: Person) -> int:
    ((count,),) = await env.sql("SELECT count(*) FROM spa.user_session WHERE sid = :s", s=who.sid)
    return int(count)


async def test_a_sign_in_proof_never_chooses_between_tenants(env: Env) -> None:
    # The nonce names no tenant, so one proof could otherwise start a fresh session in each.
    analyst = person(env, ANALYST)  # a member of tenants A and B
    nonce, now = await _sign_in_nonce(env), await env.db_now()
    for tenant in (None, TENANT_A, TENANT_B, TENANT_A):
        assert_problem(await analyst.complete(nonce, now, tenant), 400, "tenant_required")
    results = await asyncio.gather(
        *(analyst.complete(nonce, now, t) for t in (TENANT_A, TENANT_B) * 2)
    )
    assert [r.status_code for r in results] == [400] * 4
    assert await _sessions(env, analyst) == 0


async def test_several_tenants_each_start_from_their_own_challenge(env: Env) -> None:
    analyst = person(env, ANALYST)
    nonce, auth_time = await analyst.challenge(TENANT_A), await env.db_now()
    # Tenant A's challenge starts tenant A alone.
    assert_problem(await analyst.complete(nonce, auth_time, TENANT_B), 401, "unauthenticated")
    assert (await analyst.complete(nonce, auth_time, TENANT_A)).status_code == 204
    assert await _sessions(env, analyst) == 1
    assert_problem(await analyst.get("/api/v1/me", TENANT_B), 401, "reauth_required")


async def test_a_sign_in_proof_for_one_tenant_accepts_only_that_tenant(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce, now = await _sign_in_nonce(env), await env.db_now()
    assert_problem(await clerk.complete(nonce, now, TENANT_B), 404, "not_found")
    assert (await clerk.complete(nonce, now, TENANT_A)).status_code == 204
    nobody = person(env, NOBODY)
    assert_problem(await nobody.complete(await _sign_in_nonce(env), now), 403, "forbidden")


async def test_a_sign_in_nonce_proves_nothing_about_an_older_sign_in(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce, now = await _sign_in_nonce(env), await env.db_now()
    # Signed in two minutes before the nonce existed: not a sign-in made for it.
    assert_problem(await clerk.complete(nonce, now - 120), 401, "unauthenticated")
    forged = nonce[:-2] + ("AA" if nonce[-2:] != "AA" else "BB")
    assert_problem(await clerk.complete(forged, now), 401, "unauthenticated")
    assert_problem(await clerk.get("/api/v1/me"), 401, "reauth_required")


async def test_a_superseded_or_expired_challenge_fails(env: Env) -> None:
    clerk = person(env, CLERK)
    old = await clerk.challenge()
    new = await clerk.challenge()
    assert_problem(await clerk.complete(old, await env.db_now() - 5), 401, "unauthenticated")
    await env.sql(
        "UPDATE spa.step_up_challenge SET issued_at = issued_at - interval '6 minutes', "
        "expires_at = expires_at - interval '6 minutes' WHERE sid = :s",
        s=clerk.sid,
    )
    assert_problem(await clerk.complete(new, await env.db_now() - 5), 401, "unauthenticated")


async def test_concurrent_completion_has_exactly_one_winner(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce = await clerk.challenge()
    auth_time = await env.db_now() - 5
    results = await asyncio.gather(*(clerk.complete(nonce, auth_time) for _ in range(4)))
    assert sorted(r.status_code for r in results) == [204, 401, 401, 401]
    (count,) = (
        await env.sql(
            "SELECT count(*) FROM spa.audit_event WHERE actor_pseudonym = :p "
            "AND action = 'session.started'",
            p=Pseudonyms(KEY).of(_identity(clerk)),
        )
    )[0]
    assert count == 1


async def test_refused_requests_do_not_extend_the_session(env: Env) -> None:
    clerk = person(env, CLERK)
    await clerk.sign_in()
    await env.sql(
        "UPDATE spa.user_session SET last_seen_at = clock_timestamp() - "
        "interval '14 minutes' WHERE sid = :s",
        s=clerk.sid,
    )
    (before,) = (
        await env.sql("SELECT last_seen_at FROM spa.user_session WHERE sid = :s", s=clerk.sid)
    )[0]
    assert_problem(await clerk.get("/api/v1/audit-events"), 403, "forbidden")
    (after,) = (
        await env.sql("SELECT last_seen_at FROM spa.user_session WHERE sid = :s", s=clerk.sid)
    )[0]
    assert after == before


# --- Sensitive actions: fresh sign-in and locked membership ---


async def test_a_sensitive_action_needs_a_fresh_sign_in(env: Env) -> None:
    analyst = person(env, ANALYST)
    await analyst.sign_in(TENANT_A)
    response = await env.client.post("/test/sensitive", headers=analyst.headers(TENANT_A))
    assert response.status_code == 200, response.text
    await env.sql(
        "UPDATE spa.user_session SET fresh_auth_at = fresh_auth_at - "
        "interval '16 minutes' WHERE sid = :s",
        s=analyst.sid,
    )
    response = await env.client.post("/test/sensitive", headers=analyst.headers(TENANT_A))
    assert_problem(response, 401, "step_up_required")
    assert response.headers["www-authenticate"] == (
        'Bearer error="insufficient_user_authentication"'
    )


async def test_a_sensitive_action_without_the_permission_is_forbidden(env: Env) -> None:
    clerk = person(env, CLERK)
    await clerk.sign_in()
    assert_problem(
        await env.client.post("/test/sensitive", headers=clerk.headers()), 403, "forbidden"
    )


async def test_a_revoked_membership_stops_the_next_request(env: Env) -> None:
    subject = uuid4()
    await env.sql(
        "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
        "VALUES (:t, :s, 'MEMBER')",
        t=TENANT_A,
        s=subject,
    )
    await env.sql(
        "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, "
        "role) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', 'ap_clerk')",
        t=TENANT_A,
        s=subject,
        d=DIRECTORY,
    )
    caller = person(env, subject)
    await caller.sign_in()
    assert (await caller.get("/api/v1/me")).status_code == 200
    await env.sql("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s", s=subject)
    assert_problem(await caller.get("/api/v1/me"), 403, "forbidden")


# --- Database-level: the lock function, context and vocabulary ---


async def test_revocation_waits_for_a_locked_reader(env: Env) -> None:
    subject = await _member(env)
    tx = await _locked(env, subject)
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        revoke = asyncio.create_task(
            admin.execute(
                text("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s"),
                {"s": subject},
            )
        )
        await asyncio.sleep(0.3)
        assert not revoke.done(), "the revocation should wait for the reader's lock"
        await tx.commit()
        await asyncio.wait_for(revoke, timeout=10)
        await admin.commit()
    await tx.close()


async def test_a_reader_after_an_uncommitted_revocation_sees_it(env: Env) -> None:
    subject = await _member(env)
    async with connect(env.cluster, "admin", database=DATABASE) as admin:
        await admin.begin()
        await admin.execute(
            text("UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s"),
            {"s": subject},
        )
        reader = asyncio.create_task(_lock_rows(env, subject))
        await asyncio.sleep(0.3)
        assert not reader.done(), "the reader should wait for the revocation"
        await admin.commit()
        assert await asyncio.wait_for(reader, timeout=10) == []


async def _member(env: Env) -> UUID:
    subject = uuid4()
    await env.sql(
        "INSERT INTO spa.membership_subject (tenant_id, subject_oid, kind) "
        "VALUES (:t, :s, 'MEMBER')",
        t=TENANT_A,
        s=subject,
    )
    await env.sql(
        "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, "
        "role) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', 'ap_clerk')",
        t=TENANT_A,
        s=subject,
        d=DIRECTORY,
    )
    return subject


def _member_context(subject: UUID) -> Any:
    from spa.db import context

    return context.TenantContext(
        TENANT_A, context.AuthMode.MEMBER, subject=context.IdentityContext(subject, DIRECTORY)
    )


async def _locked(env: Env, subject: UUID) -> Any:
    from spa.db import context

    engine = create_async_engine(env.cluster.url("spa_app", DATABASE), poolclass=NullPool)
    connection = await engine.connect()
    await connection.begin()
    await context.apply(connection, _member_context(subject))
    found = (await connection.execute(text("SELECT role FROM auth.lock_my_membership()"))).all()
    assert found == [("ap_clerk",)]

    class Holder:
        async def commit(self) -> None:
            await connection.commit()

        async def close(self) -> None:
            await connection.close()
            await engine.dispose()

    return Holder()


async def _lock_rows(env: Env, subject: UUID) -> list[Any]:
    from spa.db import context

    engine = create_async_engine(env.cluster.url("spa_app", DATABASE), poolclass=NullPool)
    try:
        async with engine.begin() as connection:
            await context.apply(connection, _member_context(subject))
            return list(
                (await connection.execute(text("SELECT role FROM auth.lock_my_membership()"))).all()
            )
    finally:
        await engine.dispose()


async def test_the_app_cannot_revoke_or_unrevoke_and_locks_only_its_own_rows(env: Env) -> None:
    from spa.db import context

    subject = await _member(env)
    engine = create_async_engine(env.cluster.url("spa_app", DATABASE), poolclass=NullPool)
    try:
        async with engine.connect() as connection:
            await connection.begin()
            await context.apply(connection, _member_context(subject))
            with pytest.raises(Exception) as caught:
                await connection.execute(text("UPDATE spa.membership SET revoked_at = now()"))
            assert "permission denied" in str(caught.value)
            await connection.rollback()
            await connection.begin()
            # Another tenant selected: the same subject's lock returns nothing.
            other = context.TenantContext(
                TENANT_B,
                context.AuthMode.MEMBER,
                subject=context.IdentityContext(subject, DIRECTORY),
            )
            await context.apply(connection, other)
            assert (
                await connection.execute(text("SELECT * FROM auth.lock_my_membership()"))
            ).all() == []
            # Another person's identity locks nothing of this subject.
            stranger = context.TenantContext(
                TENANT_A,
                context.AuthMode.MEMBER,
                subject=context.IdentityContext(NOBODY, DIRECTORY),
            )
            await context.apply(connection, stranger)
            assert (
                await connection.execute(text("SELECT * FROM auth.lock_my_membership()"))
            ).all() == []
            await connection.rollback()
    finally:
        await engine.dispose()


# The worker gains EXECUTE in SPA-05 (R23 Q4) to reauthorize a task's human actor.
@pytest.mark.parametrize("role", ["spa_dispatcher", "spa_scanner"])
async def test_only_the_app_and_worker_may_call_the_lock(env: Env, role: str) -> None:
    async with connect(env.cluster, role, database=DATABASE) as connection:
        with pytest.raises(Exception) as caught:
            await connection.execute(text("SELECT * FROM auth.lock_my_membership()"))
        assert "permission denied" in str(caught.value)


async def test_tenant_contexts_follow_the_principal(env: Env) -> None:
    from spa.app.authz import HumanIdentity, Role
    from spa.db.auth_store import PostgresAuthTransaction

    engine = create_async_engine(env.cluster.url("spa_app", DATABASE), poolclass=NullPool)
    settings = (
        "SELECT current_setting('app.auth_mode'), current_setting('app.perm_screening'), "
        "current_setting('app.engagement_id'), current_setting('app.eng_classes')"
    )
    try:
        async with engine.begin() as connection:
            tx = PostgresAuthTransaction(connection)
            identity = HumanIdentity(AUDITOR, DIRECTORY, "s")
            row = await tx.enter_tenant(identity, TENANT_A, frozenset({Role.AUDITOR}), ENGAGEMENT)
            assert row is not None and row.record_classes == ("payment",)
            assert (await connection.execute(text(settings))).one() == (
                "auditor",
                "off",
                str(ENGAGEMENT),
                "payment",
            )
            await tx.enter_tenant(
                HumanIdentity(REVIEWER, DIRECTORY, "s"),
                TENANT_A,
                frozenset({Role.COMPLIANCE_REVIEWER}),
                None,
            )
            assert (await connection.execute(text(settings))).one() == ("member", "on", "", "")
            await tx.enter_tenant(
                HumanIdentity(ANALYST, DIRECTORY, "s"),
                TENANT_A,
                frozenset({Role.ASSURANCE_ANALYST}),
                None,
            )
            assert (await connection.execute(text(settings))).one() == ("member", "off", "", "")
            # An engagement the tenant can't see leaves no tenant context at all.
            missing = await tx.enter_tenant(identity, TENANT_A, frozenset({Role.AUDITOR}), uuid4())
            assert missing is None
            assert (
                await connection.execute(text("SELECT current_setting('app.tenant_id')"))
            ).scalar() == ""
    finally:
        await engine.dispose()


async def test_auditor_me_shows_the_engagement(env: Env) -> None:
    auditor = person(env, AUDITOR)
    await auditor.sign_in()
    body = (await auditor.get("/api/v1/me")).json()
    assert body["roles"] == ["auditor"]
    assert body["engagement"] == {
        "id": str(ENGAGEMENT),
        "period_start": "2026-01-01",
        "period_end": "2026-03-31",
        "record_classes": ["payment"],
    }


@pytest.mark.parametrize(
    "classes",
    ["ARRAY['widget']", "ARRAY['payment','Payment']", "ARRAY[]::text[]", "ARRAY['payment', NULL]"],
)
async def test_only_approved_record_classes_are_stored(env: Env, classes: str) -> None:
    with pytest.raises(Exception) as caught:
        await env.sql(
            "INSERT INTO spa.engagement (id, tenant_id, period_start, period_end, record_classes) "
            f"VALUES (gen_random_uuid(), :t, '2026-01-01', '2026-02-01', {classes})",
            t=TENANT_A,
        )
    assert "engagement_record_classes" in str(caught.value)


async def test_every_approved_class_is_storable(env: Env) -> None:
    from spa.app.authz import RecordClass

    classes = ", ".join(f"'{c.value}'" for c in RecordClass)
    await env.sql(
        "INSERT INTO spa.engagement (id, tenant_id, period_start, period_end, record_classes) "
        f"VALUES (gen_random_uuid(), :t, '2026-01-01', '2026-02-01', ARRAY[{classes}])",
        t=TENANT_A,
    )


async def test_a_membership_revoked_before_completion_cannot_finish_step_up(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce = await clerk.challenge()
    await env.sql(
        "UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :s", s=clerk.oid
    )
    assert_problem(await clerk.complete(nonce, await env.db_now() - 5), 403, "forbidden")
    assert await env.sql("SELECT 1 FROM spa.user_session WHERE sid = :s", s=clerk.sid) == []


async def test_a_failed_audit_write_leaves_no_session_and_an_unused_challenge(
    env: Env, cluster: Cluster
) -> None:
    from spa.db.auth_store import PostgresAuthTransaction

    class FailingAudit(PostgresAuthTransaction):
        async def record(self, *args: Any) -> None:
            raise RuntimeError("audit store down")

    class Store(PostgresAuthStore):
        @asynccontextmanager
        async def transaction(self) -> AsyncIterator[PostgresAuthTransaction]:
            async with super().transaction() as tx:
                yield FailingAudit(tx._connection)

    clerk = await new_clerk(env)
    nonce = await clerk.challenge()
    engine = create_async_engine(cluster.url("spa_app", DATABASE), poolclass=NullPool)
    try:
        service = IdentityService(verifier(env.provider), Store(engine), Pseudonyms(KEY))
        signed_in = await env.db_now() - 5
        with pytest.raises(RuntimeError):
            await service.complete_step_up(
                clerk.access(auth_time=signed_in), None, clerk.proof(nonce, signed_in)
            )
    finally:
        await engine.dispose()
    assert await env.sql("SELECT 1 FROM spa.user_session WHERE sid = :s", s=clerk.sid) == []
    assert (await clerk.complete(nonce, await env.db_now() - 5)).status_code == 204


# --- R20-Q1: Entra issues a new sid on a forced sign-in (A9, 2026-12-01) ---


async def test_step_up_moves_the_session_to_the_new_sign_in_session(env: Env) -> None:
    before = await new_clerk(env)
    nonce = await before.challenge()  # requested from the pre-step-up sign-in
    after = Person(env, before.oid, f"sid-{uuid4()}")  # the forced sign-in's new sid
    assert (await after.complete(nonce, await env.db_now() - 5)).status_code == 204
    assert (await after.get("/api/v1/me")).status_code == 200
    # The old sign-in session gets nothing from it.
    assert_problem(await before.get("/api/v1/me"), 401, "reauth_required")
    reasons = await env.sql(
        "SELECT action, reason FROM spa.audit_event WHERE actor_pseudonym = :p "
        "ORDER BY occurred_at",
        p=Pseudonyms(KEY).of(_identity(after)),
    )
    assert reasons == [("session.started", None), ("step_up.completed", "new_sign_in_session")]
    # The nonce is spent for both sign-in sessions.
    assert_problem(await after.complete(nonce, await env.db_now() - 4), 401, "unauthenticated")
    assert_problem(await before.complete(nonce, await env.db_now() - 4), 401, "unauthenticated")


async def test_rebinding_still_needs_matching_proof_and_token_sids(env: Env) -> None:
    before = await new_clerk(env)
    nonce = await before.challenge()
    after = Person(env, before.oid, f"sid-{uuid4()}")
    # A proof from yet another sign-in session than the completing token: refused.
    response = await after.complete(nonce, await env.db_now() - 5, sid=f"sid-{uuid4()}")
    assert_problem(response, 401, "unauthenticated")
    assert (await after.complete(nonce, await env.db_now() - 5)).status_code == 204


async def test_another_persons_nonce_never_completes(env: Env) -> None:
    owner = await new_clerk(env)
    nonce = await owner.challenge()
    intruder = await new_clerk(env)
    assert_problem(await intruder.complete(nonce, await env.db_now() - 5), 401, "unauthenticated")
    assert (await owner.complete(nonce, await env.db_now() - 5)).status_code == 204


async def test_a_nonce_from_another_tenant_never_completes(env: Env) -> None:
    analyst = person(env, ANALYST)  # a member of tenants A and B
    nonce = await analyst.challenge(TENANT_A)
    response = await analyst.complete(nonce, await env.db_now() - 5, TENANT_B)
    assert_problem(response, 401, "unauthenticated")
    assert (await analyst.complete(nonce, await env.db_now() - 5, TENANT_A)).status_code == 204


async def test_the_same_oid_in_another_directory_cannot_consume_the_nonce(env: Env) -> None:
    clerk = await new_clerk(env)
    nonce = await clerk.challenge()
    # The same oid also holds a live membership through another directory.
    await env.sql(
        "INSERT INTO spa.membership (id, tenant_id, subject_oid, directory_tid, kind, "
        "role) VALUES (gen_random_uuid(), :t, :s, :d, 'MEMBER', 'ap_approver')",
        t=TENANT_A,
        s=clerk.oid,
        d=OTHER_DIRECTORY,
    )
    twin = Person(env, clerk.oid, clerk.sid, OTHER_DIRECTORY)
    assert_problem(await twin.complete(nonce, await env.db_now() - 5), 401, "unauthenticated")
    assert (await clerk.complete(nonce, await env.db_now() - 5)).status_code == 204


async def test_an_old_live_session_gains_nothing_from_a_rebound_step_up(env: Env) -> None:
    before = await new_clerk(env)
    await before.sign_in()
    (old_fresh,) = (
        await env.sql("SELECT fresh_auth_at FROM spa.user_session WHERE sid = :s", s=before.sid)
    )[0]
    nonce = await before.challenge()
    after = Person(env, before.oid, f"sid-{uuid4()}")
    assert (await after.complete(nonce, await env.db_now() - 1)).status_code == 204
    (still,) = (
        await env.sql("SELECT fresh_auth_at FROM spa.user_session WHERE sid = :s", s=before.sid)
    )[0]
    assert still == old_fresh  # the earlier sign-in session keeps only its own state
    assert (await before.get("/api/v1/me")).status_code == 200
