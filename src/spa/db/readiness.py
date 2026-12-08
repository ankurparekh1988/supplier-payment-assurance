"""PostgreSQL readiness probe and its dedicated engine."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from spa.app.readiness import ReadinessProbe
from spa.db.auth import DatabaseAuth, database_target, database_url_with_password

__all__ = ["PostgresReadinessProbe", "database_url_with_password", "postgres_readiness_probe"]


class PostgresReadinessProbe:
    """Confirm PostgreSQL accepts a connection and answers ``SELECT 1``.

    Readiness proves connectivity only; it says nothing about schema, roles or
    row-level security, which later migrations own.
    """

    def __init__(self, engine: AsyncEngine) -> None:
        """Create the probe.

        Args:
            engine (AsyncEngine): Engine used only for readiness checks.
        """
        self._engine = engine

    async def check(self) -> None:
        """Open a connection, run ``SELECT 1`` and close it.

        Raises:
            Exception: Any connection, authentication or query failure.
        """
        async with self._engine.connect() as connection:
            await connection.execute(text("SELECT 1"))


@asynccontextmanager
async def postgres_readiness_probe(
    database_url: str, auth: DatabaseAuth
) -> AsyncIterator[ReadinessProbe]:
    """Provide a readiness probe for the application's lifetime.

    The engine uses NullPool: every check opens and closes its own connection, so a
    check cancelled by the readiness timeout can't return a half-open connection to a
    pool. Readiness is infrequent, so the extra connection setup is acceptable.

    Args:
        database_url (str): Async PostgreSQL URL.
        auth (DatabaseAuth): How the API's identity authenticates.

    Yields:
        ReadinessProbe: The probe. The engine is disposed when the context exits.
    """
    async with database_target(database_url, auth) as target:
        engine = create_async_engine(
            target.url, connect_args=dict(target.connect_args), poolclass=NullPool
        )
        try:
            yield PostgresReadinessProbe(engine)
        finally:
            await engine.dispose()
