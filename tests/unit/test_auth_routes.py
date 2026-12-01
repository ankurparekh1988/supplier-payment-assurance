"""Authentication routes fail closed without a database: unconfigured or keys unavailable."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from fastapi import FastAPI

from spa.api.app import create_app
from spa.app.identity import AuthTransaction, IdentityService, Pseudonyms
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


async def test_an_oversized_step_up_proof_is_rejected_before_verification() -> None:
    provider = Issuer()
    provider.add_key()
    body = {"id_token": "x" * (16 * 1024 + 1)}
    response = await _call(
        _app(provider), "POST", "/api/v1/step-up/complete", body, provider.sign(access_claims())
    )
    assert response.status_code == 422
