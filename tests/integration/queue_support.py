"""The local queue emulator for integration tests, and its safety guard.

SPA_TEST_QUEUE_CONNECTION must be exactly ``UseDevelopmentStorage=true``: the Azurite
account on 127.0.0.1, with its published development key, so a test can never reach a
real storage account. Every test uses its own random queue names and deletes only them.
"""

import os
import secrets
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest

from spa.adapters.storage_queue import StorageQueue, open_queue

QUEUE_CONNECTION = os.environ.get("SPA_TEST_QUEUE_CONNECTION", "")
EMULATOR = "UseDevelopmentStorage=true"


def queue_problem(connection: str) -> str | None:
    """Why this connection must not be used by tests, or None."""
    if connection != EMULATOR:
        return f"only {EMULATOR} (the local emulator) is accepted"
    return None


def require_queue() -> None:
    """Skip, or fail when integration is required, without an emulator; refuse others."""
    if not QUEUE_CONNECTION:
        if os.environ.get("SPA_REQUIRE_INTEGRATION") == "1":
            raise RuntimeError(
                "SPA_TEST_QUEUE_CONNECTION is required when SPA_REQUIRE_INTEGRATION=1"
            )
        pytest.skip("SPA_TEST_QUEUE_CONNECTION not set", allow_module_level=True)
    if problem := queue_problem(QUEUE_CONNECTION):
        pytest.fail(f"queue integration tests refused: {problem}", pytrace=False)


@asynccontextmanager
async def scratch_queue(label: str) -> AsyncIterator[StorageQueue]:
    """A new, uniquely named queue, deleted afterwards."""
    name = f"it-{secrets.token_hex(6)}-{label}"
    async with open_queue(QUEUE_CONNECTION, name) as queue:
        await queue.create()
        try:
            yield queue
        finally:
            await queue.drop()
