"""Authentication routes fail closed without a database: unconfigured or keys unavailable."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from spa.api.app import create_app
from spa.app.identity import AuthTransaction, IdentityService, Pseudonyms
from spa.app.lifecycle import WindowClosedError
from tests.tokens import Issuer, access_claims, verifier

ROUTES = [
    ("GET", "/api/v1/me", None),
    ("POST", "/api/v1/step-up/challenge", None),
    ("POST", "/api/v1/step-up/complete", {"id_token": "x"}),
    ("GET", "/api/v1/audit-events", None),
]


class _Probe:
    async def check(self) -> None:
        return None


@asynccontextmanager
async def _probe() -> AsyncIterator[_Probe]:
    yield _Probe()


class _NoDatabase:
    """Any transaction is a test failure: refusals must happen before the database."""

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AuthTransaction]:
        raise AssertionError("the database must not be reached")
        yield  # pragma: no cover


async def _call(
    app: FastAPI, method: str, path: str, body: Any, token: str | None
) -> httpx.Response:
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            return await client.request(method, path, json=body, headers=headers)


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
async def test_without_sign_in_configured_every_route_is_unavailable(
    method: str, path: str, body: Any
) -> None:
    app = create_app(_probe, readiness_timeout_seconds=1)
    response = await _call(app, method, path, body, "anything")
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "service_unavailable"


def _app(provider: Issuer) -> FastAPI:
    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        yield IdentityService(verifier(provider), _NoDatabase(), Pseudonyms(b"k" * 32))

    return create_app(_probe, readiness_timeout_seconds=1, identity_provider=identity)


async def test_a_sign_in_nonce_needs_no_token_and_no_database() -> None:
    first = await _call(_app(Issuer()), "POST", "/api/v1/sign-in/nonce", None, None)
    assert first.status_code == 200 and first.headers["cache-control"] == "no-store"
    assert set(first.json()) == {"nonce", "expires_in"} and first.json()["expires_in"] == 600


async def test_without_sign_in_configured_there_is_no_sign_in_nonce() -> None:
    app = create_app(_probe, readiness_timeout_seconds=1)
    response = await _call(app, "POST", "/api/v1/sign-in/nonce", None, None)
    assert response.status_code == 503


@pytest.mark.parametrize(("method", "path", "body"), ROUTES)
async def test_unavailable_keys_are_503_not_401(method: str, path: str, body: Any) -> None:
    provider = Issuer(fail=True)
    provider.add_key()
    response = await _call(_app(provider), method, path, body, provider.sign(access_claims()))
    assert response.status_code == 503 and response.json()["code"] == "service_unavailable"
    assert "www-authenticate" not in response.headers


@pytest.mark.parametrize("authorization", [None, "", "Basic abc", "Bearer ", "Bearer bad.token"])
async def test_missing_or_bad_bearer_is_401_with_a_challenge(authorization: str | None) -> None:
    provider = Issuer()
    provider.add_key()
    app = _app(provider)
    headers = {"Authorization": authorization} if authorization is not None else {}
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.get("/api/v1/me", headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "type": "about:blank",
        "title": "Authentication required",
        "status": 401,
        "code": "unauthenticated",
    }


MARKER = "SECRET-MARKER-eyJhbGciOi"


@pytest.mark.parametrize(
    "body",
    [
        {"id_token": MARKER + "x" * (16 * 1024)},  # oversized
        {"id_token": {"nested": MARKER}},  # wrong type
        {"token": MARKER},  # missing field
        MARKER,  # not an object
    ],
    ids=["oversized", "nested", "missing", "not an object"],
)
async def test_malformed_proofs_are_refused_without_echo(
    body: Any, caplog: pytest.LogCaptureFixture
) -> None:
    provider = Issuer()
    provider.add_key()
    with caplog.at_level("DEBUG"):
        response = await _call(
            _app(provider),
            "POST",
            "/api/v1/step-up/complete",
            body,
            provider.sign(access_claims()),
        )
    assert response.status_code == 422
    assert response.headers["content-type"] == "application/problem+json"
    assert response.headers["cache-control"] == "no-store"
    assert response.json() == {
        "type": "about:blank",
        "title": "Invalid request",
        "status": 422,
        "code": "invalid_request",
    }
    assert MARKER not in response.text
    assert MARKER not in caplog.text


async def test_malformed_json_is_refused_without_echo() -> None:
    provider = Issuer()
    provider.add_key()
    app = _app(provider)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.post(
                "/api/v1/step-up/complete",
                content=b'{"id_token": "' + MARKER.encode() + b'"',
                headers={
                    "Authorization": f"Bearer {provider.sign(access_claims())}",
                    "Content-Type": "application/json",
                },
            )
    assert response.status_code == 422 and response.json()["code"] == "invalid_request"
    assert MARKER not in response.text


@pytest.mark.parametrize(
    "params",
    [
        {"limit": "0"},
        {"limit": "101"},
        {"limit": MARKER},
        {"after_id": "00000000-0000-4000-8000-000000000001"},
        {"after_occurred_at": "2026-12-01T10:00:00+00:00"},
        {
            "after_occurred_at": "2026-12-01T10:00:00",
            "after_id": "00000000-0000-4000-8000-000000000001",
        },
        {"after_occurred_at": "1764583200", "after_id": "00000000-0000-4000-8000-000000000001"},
        {
            "after_occurred_at": "2026-13-45T99:00:00Z",
            "after_id": "00000000-0000-4000-8000-000000000001",
        },
        {"after_occurred_at": MARKER, "after_id": "00000000-0000-4000-8000-000000000001"},
        # Valid ISO times whose conversion to UTC leaves the calendar (R21).
        {
            "after_occurred_at": "0001-01-01T00:00:00+01:00",
            "after_id": "00000000-0000-4000-8000-000000000001",
        },
        {
            "after_occurred_at": "9999-12-31T23:59:59-01:00",
            "after_id": "00000000-0000-4000-8000-000000000001",
        },
    ],
)
async def test_bad_audit_cursors_are_refused_before_any_lookup(params: dict[str, str]) -> None:
    provider = Issuer()
    provider.add_key()
    app = _app(provider)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            response = await client.get(
                "/api/v1/audit-events",
                params=params,
                headers={"Authorization": f"Bearer {provider.sign(access_claims())}"},
            )
    assert response.status_code == 422, response.text
    assert response.json()["code"] == "invalid_request"
    assert MARKER not in response.text


class _ClosedWindow:
    """The database refuses the transaction: the window isn't open."""

    @asynccontextmanager
    async def transaction(self) -> AsyncIterator[AuthTransaction]:
        raise WindowClosedError("window refused: CLOSING")
        yield  # pragma: no cover


# Step-up completion refuses the dummy ID token before it reaches the database.
@pytest.mark.parametrize(("method", "path", "body"), [r for r in ROUTES if "complete" not in r[1]])
async def test_a_window_refused_by_the_database_is_503_problem(
    method: str, path: str, body: Any
) -> None:
    provider = Issuer()
    provider.add_key()

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        yield IdentityService(verifier(provider), _ClosedWindow(), Pseudonyms(b"k" * 32))

    app = create_app(_probe, readiness_timeout_seconds=1, identity_provider=identity)
    response = await _call(app, method, path, body, provider.sign(access_claims()))
    assert response.status_code == 503
    assert response.headers["content-type"] == "application/problem+json"
    assert response.json()["code"] == "service_unavailable"


async def test_a_step_up_burst_is_refused_with_429_before_the_database() -> None:
    from spa.app.rate_limit import StepUpLimiter

    provider = Issuer()
    provider.add_key()
    limiter = StepUpLimiter(burst=1, per_second=0)

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        # The first request reaches the store (a closed window: 503); the second never does.
        yield IdentityService(verifier(provider), _ClosedWindow(), Pseudonyms(b"k" * 32), limiter)

    app = create_app(_probe, readiness_timeout_seconds=1, identity_provider=identity)
    token = provider.sign(access_claims())
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://t") as client:
            headers = {"Authorization": f"Bearer {token}"}
            first = await client.post("/api/v1/step-up/challenge", headers=headers)
            second = await client.post("/api/v1/step-up/challenge", headers=headers)
    assert first.status_code == 503
    assert second.status_code == 429
    assert second.headers["content-type"] == "application/problem+json"
    assert second.json()["code"] == "rate_limited"


async def test_an_unverified_token_never_spends_anyone_s_budget() -> None:
    from spa.app.rate_limit import StepUpLimiter

    provider = Issuer()
    provider.add_key()
    limiter = StepUpLimiter(burst=1, per_second=0, global_burst=1, global_per_second=0)

    @asynccontextmanager
    async def identity() -> AsyncIterator[IdentityService]:
        yield IdentityService(verifier(provider), _ClosedWindow(), Pseudonyms(b"k" * 32), limiter)

    app = create_app(_probe, readiness_timeout_seconds=1, identity_provider=identity)
    response = await _call(app, "POST", "/api/v1/step-up/challenge", None, "not.a.token")
    assert response.status_code == 401
    assert len(limiter) == 0
