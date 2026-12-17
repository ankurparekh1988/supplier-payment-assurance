import asyncio
import re
import time
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from pathlib import Path

import httpx
import pytest
from fastapi import FastAPI

from spa.api.app import create_app
from spa.app.readiness import ReadinessProbe


class FakeProbe:
    """Probe whose behaviour each test controls."""

    def __init__(self, behaviour: str) -> None:
        self.behaviour = behaviour

    async def check(self) -> None:
        if self.behaviour == "fail":
            raise ConnectionRefusedError("postgresql://user:secret@db:5432/spa refused")
        if self.behaviour == "hang":
            await asyncio.Event().wait()


def _provider(probe: FakeProbe, closed: list[bool]) -> AbstractAsyncContextManager[ReadinessProbe]:
    @asynccontextmanager
    async def provide() -> AsyncIterator[ReadinessProbe]:
        try:
            yield probe
        finally:
            closed.append(True)

    return provide()


@asynccontextmanager
async def _client(app: FastAPI) -> AsyncIterator[httpx.AsyncClient]:
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


def _app(behaviour: str, closed: list[bool] | None = None, **kwargs: object) -> FastAPI:
    probe = FakeProbe(behaviour)
    sink = closed if closed is not None else []
    return create_app(lambda: _provider(probe, sink), readiness_timeout_seconds=0.5, **kwargs)  # type: ignore[arg-type]


async def test_health_is_ok_even_when_dependency_fails() -> None:
    async with _client(_app("fail")) as client:
        response = await client.get("/health")
    assert response.status_code == 200
    assert response.json() == {"status": "ok"}


async def test_ready_when_probe_succeeds() -> None:
    async with _client(_app("ok")) as client:
        response = await client.get("/ready")
    assert response.status_code == 200
    assert response.json() == {"status": "ready"}


async def test_unavailable_body_is_generic() -> None:
    async with _client(_app("fail")) as client:
        response = await client.get("/ready")
    assert response.status_code == 503
    # The probe's error text (with a fake credential) must never reach the client.
    assert response.json() == {"status": "unavailable"}
    assert "secret" not in response.text


async def test_hanging_probe_is_bounded_by_the_budget() -> None:
    async with _client(_app("hang")) as client:
        started = time.monotonic()
        response = await client.get("/ready")
        elapsed = time.monotonic() - started
    assert response.status_code == 503
    assert elapsed < 1.5  # budget 0.5 s plus scheduling slack


async def test_probe_resources_are_released_at_shutdown() -> None:
    closed: list[bool] = []
    async with _client(_app("ok", closed)) as client:
        await client.get("/ready")
        assert closed == []
    assert closed == [True]


async def test_static_ui_has_no_fallback_over_api_errors(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>", encoding="utf-8")
    async with _client(_app("fail", web_dist_dir=tmp_path)) as client:
        index = await client.get("/")
        missing = await client.get("/api/does-not-exist")
        ready = await client.get("/ready")
    assert index.status_code == 200
    assert "<title>ui</title>" in index.text
    assert missing.status_code == 404
    assert "<title>" not in missing.text
    assert ready.status_code == 503
    assert ready.json() == {"status": "unavailable"}


@pytest.mark.parametrize("dist", [None, "missing-dir"])
async def test_ui_is_not_mounted_without_a_build(tmp_path: Path, dist: str | None) -> None:
    web = tmp_path / dist if dist else None
    async with _client(_app("ok", web_dist_dir=web)) as client:
        response = await client.get("/")
    assert response.status_code == 404


CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
    "connect-src 'self' https://login.microsoftonline.com; frame-src 'none'; "
    "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
)


async def test_the_static_ui_carries_its_security_headers(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>", encoding="utf-8")
    (tmp_path / "app.js").write_text("console.log(1)", encoding="utf-8")
    async with _client(_app("ok", web_dist_dir=tmp_path)) as client:
        for path in ("/", "/app.js"):
            response = await client.get(path)
            assert response.status_code == 200
            policy = response.headers["content-security-policy"]
            assert re.sub(r" 'nonce-[A-Za-z0-9_-]+'", "", policy) == CSP
            assert ("'nonce-" in policy) == (path == "/")
            assert response.headers["referrer-policy"] == "no-referrer"
            assert response.headers["x-content-type-options"] == "nosniff"


NONCED_PAGE = (
    '<!doctype html><meta property="csp-nonce" nonce="SPA-CSP-NONCE">'
    '<script type="module" nonce="SPA-CSP-NONCE" src="/app.js"></script>'
)


async def test_each_page_load_gets_its_own_style_nonce(tmp_path: Path) -> None:
    # Material UI writes its styles at runtime; only styles carrying this load's nonce run.
    (tmp_path / "index.html").write_text(NONCED_PAGE, encoding="utf-8")
    async with _client(_app("ok", web_dist_dir=tmp_path)) as client:
        responses = [await client.get(p) for p in ("/", "/", "/index.html")]
    nonces = []
    for response in responses:
        assert response.status_code == 200
        assert "SPA-CSP-NONCE" not in response.text
        policy = response.headers["content-security-policy"]
        [nonce] = re.findall(r"'nonce-([A-Za-z0-9_-]{22,})'", policy)
        assert policy == CSP.replace("style-src 'self'", f"style-src 'self' 'nonce-{nonce}'")
        assert response.text.count(f'nonce="{nonce}"') == 2
        assert response.headers["cache-control"] == "no-store"
        nonces.append(nonce)
    assert len(set(nonces)) == 3


async def test_conditional_requests_never_reuse_a_page_nonce(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text(NONCED_PAGE, encoding="utf-8")
    async with _client(_app("ok", web_dist_dir=tmp_path)) as client:
        first = await client.get("/")
        again = await client.get("/", headers={"if-none-match": first.headers.get("etag", "*")})
    assert again.status_code == 200
    assert "etag" not in again.headers


async def test_api_responses_do_not_get_the_ui_policy(tmp_path: Path) -> None:
    (tmp_path / "index.html").write_text("<!doctype html><title>ui</title>", encoding="utf-8")
    async with _client(_app("ok", web_dist_dir=tmp_path)) as client:
        ready = await client.get("/ready")
        missing = await client.get("/api/does-not-exist")
    assert "content-security-policy" not in ready.headers
    assert "content-security-policy" not in missing.headers
