"""The pooled runtime engine that request and job transactions use."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from spa.db.auth import DatabaseAuth, DatabaseTarget, database_target
from spa.db.window_state import ADMISSION_OPTION, Admission


def runtime_engine(
    target: DatabaseTarget, *, pool_size: int = 5, admission: Admission | None = None
) -> AsyncEngine:
    """Create the pooled engine for one runtime identity.

    Security settings are transaction-local, so a connection returned to the pool
    carries none. The pool also rolls back every returned connection; if that rollback
    fails, SQLAlchemy discards the connection instead of reusing it, so a connection in
    an unknown state is never handed out again.

    Args:
        target (DatabaseTarget): The identity's URL and driver arguments (from
            :func:`spa.db.auth.database_target`).
        pool_size (int): Connections kept open.
        admission (Admission | None): Admit every transaction through the database's
            window state (hosted); None asks nothing (local development).

    Returns:
        AsyncEngine: The engine. The caller disposes it.
    """
    options = {} if admission is None else {ADMISSION_OPTION: admission}
    return create_async_engine(
        target.url,
        connect_args=dict(target.connect_args),
        pool_size=pool_size,
        max_overflow=0,
        pool_reset_on_return="rollback",
        pool_pre_ping=True,
        hide_parameters=True,
        execution_options=options,
    )


@asynccontextmanager
async def identity_engine(
    database_url: str,
    auth: DatabaseAuth,
    *,
    pool_size: int = 5,
    admission: Admission | None = None,
) -> AsyncIterator[AsyncEngine]:
    """The pooled engine for one identity, with its credential, for the caller's lifetime.

    Args:
        database_url (str): Async PostgreSQL URL for the identity.
        auth (DatabaseAuth): How the identity authenticates.
        pool_size (int): Connections kept open.
        admission (Admission | None): As for :func:`runtime_engine`.

    Yields:
        AsyncEngine: The engine, disposed (and its credential closed) on exit.
    """
    async with database_target(database_url, auth) as target:
        engine = runtime_engine(target, pool_size=pool_size, admission=admission)
        try:
            yield engine
        finally:
            await engine.dispose()


async def require_identity(engine: AsyncEngine, role: str) -> None:
    """Refuse to run unless the engine logs in as ``role``.

    Args:
        engine (AsyncEngine): The process's engine.
        role (str): The identity this process must use.

    Raises:
        RuntimeError: If it connects as anyone else.
    """
    async with engine.connect() as connection:
        current = await connection.scalar(text("SELECT current_user"))
    if current != role:
        raise RuntimeError(f"this job must connect as {role}")
