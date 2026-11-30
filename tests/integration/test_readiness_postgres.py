"""Readiness against a real PostgreSQL, with outages injected by a local TCP proxy.

Set SPA_TEST_DATABASE_URL (postgresql+asyncpg://...). CI also sets
SPA_REQUIRE_INTEGRATION=1 so a missing database fails instead of skipping.
"""

import asyncio
import os
import time
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit, urlunsplit

import httpx
import pytest

from spa.main import build_app
from spa.settings import Settings

pytestmark = pytest.mark.integration

DB_URL = os.environ.get("SPA_TEST_DATABASE_URL", "")
if not DB_URL:
    if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
        raise RuntimeError("SPA_TEST_DATABASE_URL is required when SPA_REQUIRE_INTEGRATION=1")
    pytest.skip("SPA_TEST_DATABASE_URL not set", allow_module_level=True)

BUDGET = 1.0


class ToggleProxy:
    """TCP proxy to PostgreSQL that can forward, refuse or swallow connections."""

    def __init__(self, target_host: str, target_port: int) -> None:
        self.target = (target_host, target_port)
        self.mode = "forward"
        self.port = 0
        self._server: asyncio.Server | None = None
        self._tasks: set[asyncio.Task[None]] = set()

    async def start(self) -> None:
        self._server = await asyncio.start_server(self._handle, "127.0.0.1", self.port)
        self.port = self._server.sockets[0].getsockname()[1]

    async def stop(self) -> None:
        # Closing the listener makes new connections fail with "connection refused".
        # Handlers are cancelled first: since Python 3.12, wait_closed() waits for them.
        if self._server:
            self._server.close()
        for task in list(self._tasks):
            task.cancel()
        await asyncio.gather(*self._tasks, return_exceptions=True)
        if self._server:
            await self._server.wait_closed()
            self._server = None

    async def _handle(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        handler = asyncio.current_task()
        if handler is not None:
            self._tasks.add(handler)
            handler.add_done_callback(self._tasks.discard)
        if self.mode == "blackhole":
            # Accept, then never answer: the client must time out by itself.
            try:
                await asyncio.Event().wait()
            finally:
                writer.close()
        up_reader, up_writer = await asyncio.open_connection(*self.target)

        async def pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            finally:
                dst.close()

        for coro in (pipe(reader, up_writer), pipe(up_reader, writer)):
            task = asyncio.create_task(coro)
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)


def _with_endpoint(url: str, host: str, port: int, password: str | None = None) -> str:
    parts = urlsplit(url)
    user = parts.username or ""
    pwd = password if password is not None else (parts.password or "")
    return urlunsplit(parts._replace(netloc=f"{user}:{pwd}@{host}:{port}"))


@asynccontextmanager
async def _client(url: str) -> AsyncIterator[httpx.AsyncClient]:
    settings = Settings(database_url=url, readiness_timeout_seconds=BUDGET)
    app = build_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client


@pytest.fixture
async def proxy() -> AsyncIterator[ToggleProxy]:
    target = urlsplit(DB_URL)
    p = ToggleProxy(target.hostname or "127.0.0.1", target.port or 5432)
    await p.start()
    yield p
    await p.stop()


async def _ready(client: httpx.AsyncClient) -> tuple[int, float]:
    started = time.monotonic()
    response = await client.get("/ready")
    return response.status_code, time.monotonic() - started


async def test_ready_with_real_postgres() -> None:
    async with _client(DB_URL) as client:
        status, _ = await _ready(client)
    assert status == 200


async def test_outage_then_recovery(proxy: ToggleProxy) -> None:
    async with _client(_with_endpoint(DB_URL, "127.0.0.1", proxy.port)) as client:
        assert (await _ready(client))[0] == 200

        await proxy.stop()  # database unreachable: connection refused
        status, elapsed = await _ready(client)
        assert status == 503
        assert elapsed < BUDGET + 1.0
        assert (await client.get("/health")).status_code == 200

        await proxy.start()  # same port, database back
        assert (await _ready(client))[0] == 200


async def test_hanging_connection_is_bounded(proxy: ToggleProxy) -> None:
    proxy.mode = "blackhole"
    async with _client(_with_endpoint(DB_URL, "127.0.0.1", proxy.port)) as client:
        status, elapsed = await _ready(client)
    assert status == 503
    assert elapsed < BUDGET + 1.0


async def test_password_supplied_separately_from_the_url() -> None:
    target = urlsplit(DB_URL)
    host, port = target.hostname or "127.0.0.1", target.port or 5432
    url_without_password = urlunsplit(target._replace(netloc=f"{target.username}@{host}:{port}"))
    settings = Settings(
        database_url=url_without_password,
        database_password=target.password,
        readiness_timeout_seconds=BUDGET,
    )
    app = build_app(settings)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.get("/ready")).status_code == 200


async def test_bad_credentials_are_not_ready() -> None:
    target = urlsplit(DB_URL)
    url = _with_endpoint(
        DB_URL, target.hostname or "127.0.0.1", target.port or 5432, "wrong-password"
    )
    async with _client(url) as client:
        response = await client.get("/ready")
    assert response.status_code == 503
    assert response.json() == {"status": "unavailable"}


async def test_api_starts_while_database_is_down(proxy: ToggleProxy) -> None:
    await proxy.stop()
    async with _client(_with_endpoint(DB_URL, "127.0.0.1", proxy.port)) as client:
        assert (await client.get("/health")).status_code == 200
        assert (await _ready(client))[0] == 503
