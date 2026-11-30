"""PostgreSQL readiness probe and its dedicated engine."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import URL, make_url, text
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from sqlalchemy.pool import NullPool

from spa.app.readiness import ReadinessProbe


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


def database_url_with_password(database_url: str, password: str | None) -> URL:
    """Return the database URL with a separately supplied password applied.

    Building a ``URL`` object (not string concatenation) means a password with ``@``,
    ``/`` or ``:`` needs no escaping.

    Args:
        database_url (str): Async PostgreSQL URL, with or without a password.
        password (str | None): Password to use, or None to keep the URL's own.

    Returns:
        URL: The URL to connect with.

    Raises:
        ValueError: If the URL can't be parsed. The message never includes the URL.
    """
    try:
        url = make_url(database_url)
    except (ArgumentError, ValueError):
        # The parser's message can echo the URL, password included.
        raise ValueError("database_url is malformed") from None
    return url if password is None else url.set(password=password)


@asynccontextmanager
async def postgres_readiness_probe(
    database_url: str, password: str | None = None
) -> AsyncIterator[ReadinessProbe]:
    """Provide a readiness probe for the application's lifetime.

    The engine uses NullPool: every check opens and closes its own connection, so a
    check cancelled by the readiness timeout can't return a half-open connection to a
    pool. Readiness is infrequent, so the extra connection setup is acceptable.

    Args:
        database_url (str): Async PostgreSQL URL.
        password (str | None): Password supplied separately from the URL, if any.

    Yields:
        ReadinessProbe: The probe. The engine is disposed when the context exits.
    """
    engine = create_async_engine(
        database_url_with_password(database_url, password), poolclass=NullPool
    )
    try:
        yield PostgresReadinessProbe(engine)
    finally:
        await engine.dispose()
