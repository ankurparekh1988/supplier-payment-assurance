"""The Entra password callable against a real server, with the role's password as "token".

What runs locally is the driver plumbing: asyncpg awaits the callable for each new
physical connection, and the cache decides when a new token is requested. Real Entra
tokens, TLS to Azure and the server's token check are proven only in the hosted window.
"""

from typing import Any

from azure.core.credentials import AccessToken
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.db.auth import REFRESH_MARGIN_SECONDS, DatabaseTarget, TokenPassword
from spa.db.engine import runtime_engine
from tests.integration.db.support import Cluster, require_database

require_database()


class PasswordAsToken:
    """Issues the role's real password as its token, so the server accepts it."""

    def __init__(self, password: str, clock: list[float]) -> None:
        self.password = password
        self.clock = clock
        self.requests = 0

    async def get_token(self, *_: str, **__: Any) -> AccessToken:
        self.requests += 1
        return AccessToken(self.password, int(self.clock[0] + 3600))

    async def close(self) -> None:
        return None

    async def __aenter__(self) -> "PasswordAsToken":
        return self

    async def __aexit__(self, *_: object) -> None:
        return None


class Counting(TokenPassword):
    calls = 0

    async def __call__(self) -> str:
        self.calls += 1
        return await super().__call__()


def _target(cluster: Cluster, credential: PasswordAsToken, clock: list[float]) -> DatabaseTarget:
    url = cluster.url("spa_app").set(password=None)
    return DatabaseTarget(url, {"password": Counting(credential, clock=lambda: clock[0])})


async def test_every_physical_connect_awaits_the_callable_and_shares_one_token(
    cluster: Cluster,
) -> None:
    clock = [0.0]
    credential = PasswordAsToken(cluster.passwords["spa_app"], clock)
    target = _target(cluster, credential, clock)
    engine = create_async_engine(
        target.url, connect_args=dict(target.connect_args), poolclass=NullPool
    )
    try:
        for _ in range(3):
            async with engine.connect() as connection:
                assert await connection.scalar(text("SELECT current_user")) == "spa_app"
    finally:
        await engine.dispose()

    assert target.connect_args["password"].calls == 3
    assert credential.requests == 1


async def test_a_pooled_connection_outlives_its_token_and_a_new_one_gets_a_fresh_token(
    cluster: Cluster,
) -> None:
    clock = [0.0]
    credential = PasswordAsToken(cluster.passwords["spa_app"], clock)
    engine = runtime_engine(_target(cluster, credential, clock), pool_size=1)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        clock[0] += 3600 - REFRESH_MARGIN_SECONDS
        # The pooled connection is reused: no token is presented, so none is requested.
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        assert credential.requests == 1
        async with engine.connect() as connection:
            await connection.invalidate()
        # A new physical connection: the token is near expiry, so a new one is requested.
        async with engine.connect() as connection:
            await connection.execute(text("SELECT 1"))
        assert credential.requests == 2
    finally:
        await engine.dispose()
