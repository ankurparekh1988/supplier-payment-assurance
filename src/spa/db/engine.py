"""The pooled runtime engine that request and job transactions use."""

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from spa.db.readiness import database_url_with_password


def runtime_engine(database_url: str, password: str | None, *, pool_size: int = 5) -> AsyncEngine:
    """Create the pooled engine for one runtime identity.

    Security settings are transaction-local, so a connection returned to the pool
    carries none. The pool also rolls back every returned connection; if that rollback
    fails, SQLAlchemy discards the connection instead of reusing it, so a connection in
    an unknown state is never handed out again.

    Args:
        database_url (str): Async PostgreSQL URL for the identity.
        password (str | None): Password supplied separately from the URL, if any.
        pool_size (int): Connections kept open.

    Returns:
        AsyncEngine: The engine. The caller disposes it.
    """
    return create_async_engine(
        database_url_with_password(database_url, password),
        pool_size=pool_size,
        max_overflow=0,
        pool_reset_on_return="rollback",
        pool_pre_ping=True,
        hide_parameters=True,
    )
