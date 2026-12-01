"""Alembic environment: async engine, preflight check, one transaction per run."""

import asyncio

from alembic import context
from sqlalchemy import Connection
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from spa.db import preflight
from spa.db.migrate import VERSION_SCHEMA


def _run(connection: Connection) -> None:
    preflight.check(connection)
    context.configure(
        connection=connection,
        target_metadata=None,  # raw-SQL migrations; no autogenerate
        version_table_schema=VERSION_SCHEMA,
        transactional_ddl=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def _run_async() -> None:
    engine = create_async_engine(
        context.config.attributes["url"], poolclass=NullPool, hide_parameters=True
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run)
            await connection.commit()
    finally:
        await engine.dispose()


if context.is_offline_mode():
    raise RuntimeError("offline (SQL script) mode isn't supported")
asyncio.run(_run_async())
