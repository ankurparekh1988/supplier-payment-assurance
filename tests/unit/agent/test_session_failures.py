"""The agent transaction's failures before any statement: checkout, connect, a forged scope."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any

import pytest
import sqlalchemy.exc

from spa.agent.ports import AgentRefusal
from spa.db import agent_session
from tests.unit.agent.memory import binding


class _Engine:
    """An engine whose checkout fails as a full pool or an unreachable server does."""

    def __init__(self, error: BaseException) -> None:
        self.error = error

    @asynccontextmanager
    async def connect(self) -> AsyncIterator[Any]:
        raise self.error
        yield  # pragma: no cover


@pytest.mark.parametrize(
    "error",
    [
        sqlalchemy.exc.TimeoutError("QueuePool limit reached"),  # a full one-connection pool
        ConnectionRefusedError("refused"),
        TimeoutError("connect timed out"),  # the driver's own, not the run's deadline
    ],
    ids=["pool", "refused", "connect-timeout"],
)
async def test_a_failed_checkout_or_connect_is_tool_failed(error: BaseException) -> None:
    engine: Any = _Engine(error)
    outcome = await agent_session.read(engine, binding(), None, {}, 0)
    assert outcome is AgentRefusal.TOOL_FAILED


async def test_only_a_sealed_scope_is_read() -> None:
    class Forged:
        tenant_id = case_id = requester_oid = requester_directory = None
        deadline = datetime.now(UTC)

    with pytest.raises(TypeError):
        await agent_session.read(_Engine(RuntimeError()), Forged(), None, {}, 0)  # type: ignore[arg-type]
