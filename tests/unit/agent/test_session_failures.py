"""The agent transaction's failures before any statement: checkout, connect, a forged scope.

Also the rights the requester must still hold, and a binding whose ledger read hangs.
"""

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, cast
from uuid import uuid4

import pytest
import sqlalchemy.exc

from spa.agent.ports import AgentRefusal
from spa.app.authz import MATRIX, Permission, Role
from spa.app.spend_runs import Takeover, TakeoverKind
from spa.app.tasks import HumanActor, Task
from spa.db import agent_session
from spa.domain.envelope import Envelope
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


def test_the_rights_check_needs_case_read_as_well_as_investigation_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Equal in today's matrix; a role that may request but not read is refused all the same.
    analyst = Role.ASSURANCE_ANALYST
    roles = frozenset({analyst.value})
    assert agent_session.rights_refusal(roles, binding()) is None
    narrowed = {**MATRIX, analyst: MATRIX[analyst] - {Permission.CASE_READ}}
    monkeypatch.setattr(agent_session, "MATRIX", narrowed)
    assert agent_session.rights_refusal(roles, binding()) is AgentRefusal.ACTOR_REVOKED


class _Hanging:
    """A run authority whose ledger read never answers."""

    async def running(self, *_: Any) -> Any:
        await asyncio.Event().wait()


async def test_a_ledger_read_that_never_answers_ends_the_binding_by_the_run_bound(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(agent_session, "AUTHORITY_SECONDS", 0.05)
    reads = agent_session.PostgresAgentReads(cast(Any, _Engine(AssertionError())), _Hanging())
    task = Task(
        Envelope(uuid4(), uuid4(), "investigation_run", "k", datetime.now(UTC), 0), uuid4(),
        HumanActor(uuid4(), uuid4()),
    )  # fmt: skip
    started = Takeover(TakeoverKind.STARTED, 1)
    found = await asyncio.wait_for(reads.bind_run(task, uuid4(), 1, started), timeout=5)
    assert found is AgentRefusal.RUN_DEADLINE
