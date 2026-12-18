"""The local Azurite table and blob services for ledger tests, and their safety guard.

SPA_TEST_TABLE_CONNECTION must be exactly ``UseDevelopmentStorage=true`` (the emulator on
127.0.0.1 with its published development key), so a test can never reach a real account.
Every test uses its own random table and container names and deletes only them.
"""

import os
import secrets
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest

from spa.adapters.ledger_snapshots import BlobSnapshotStore
from spa.adapters.ledger_table import TableLedgerStore

TABLE_CONNECTION = os.environ.get("SPA_TEST_TABLE_CONNECTION", "")
EMULATOR = "UseDevelopmentStorage=true"


def require_table() -> None:
    """Skip, or fail when integration is required, without the emulator; refuse others."""
    if not TABLE_CONNECTION:
        if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
            raise RuntimeError(
                "SPA_TEST_TABLE_CONNECTION is required when SPA_REQUIRE_INTEGRATION=1"
            )
        pytest.skip("SPA_TEST_TABLE_CONNECTION not set")
    if TABLE_CONNECTION != EMULATOR:
        pytest.fail(f"ledger integration tests refused: only {EMULATOR}", pytrace=False)


@asynccontextmanager
async def scratch_table() -> AsyncIterator[TableLedgerStore]:
    """A new, uniquely named ledger table, deleted afterwards."""
    require_table()
    async with TableLedgerStore.from_connection(
        TABLE_CONNECTION, f"it{secrets.token_hex(6)}"
    ) as store:
        await store.create_table()
        try:
            yield store
        finally:
            await store.delete_table()


@asynccontextmanager
async def scratch_container() -> AsyncIterator[BlobSnapshotStore]:
    """A new, uniquely named snapshot container, deleted afterwards."""
    require_table()
    async with BlobSnapshotStore.from_connection(
        TABLE_CONNECTION, f"it-{secrets.token_hex(6)}"
    ) as store:
        await store.create_container()
        try:
            yield store
        finally:
            await store.delete_container()


@asynccontextmanager
async def scratch_backing() -> AsyncIterator[
    Callable[[], AbstractAsyncContextManager[TableLedgerStore]]
]:
    """A new ledger table; yields a factory of independent clients on it, deleted afterwards.

    Each client is its own connection, so a test can race separate clients or drop one
    and reopen the persisted table the way a restarted process would.
    """
    require_table()
    name = f"it{secrets.token_hex(6)}"

    def client() -> AbstractAsyncContextManager[TableLedgerStore]:
        return TableLedgerStore.from_connection(TABLE_CONNECTION, name)

    async with client() as admin:
        await admin.create_table()
        try:
            yield client
        finally:
            await admin.delete_table()
