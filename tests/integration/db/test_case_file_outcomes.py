"""A started run's outcome through the real worker path, with an offline scripted model.

The run event goes through the real consumer, handlers, fenced steps, binding, runner and
validator under the ``spa_worker`` login; only the model is scripted (the e2e worker's
runner). A run that ends without a draft records its outcome, code and the validator's
codes once, in ``agent_run``. A crash between steps never sends the model a second
request, and never publishes a draft the ledger did not close as drafted.
"""

from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from typing import Any
from uuid import UUID

import pytest

from spa.agent.ports import AgentRefusal, QualificationScope
from spa.app.investigations import RUN, RunRequest, RunResult
from spa.app.spend_runs import Runs, Takeover
from spa.app.tasks import Handler, Lease, Task
from spa.db.agent_qualify import qualify
from spa.db.agent_session import PostgresAgentReads, agent_engine
from tests.e2e.worker import FixtureChat, FixtureRunner, _draft
from tests.integration.db.checkpoint_env import target
from tests.integration.db.ingest_env import DATABASE, TENANT_A, ingest_db  # noqa: F401
from tests.integration.db.support import require_database
from tests.integration.db.test_case_file_publication import (  # noqa: F401
    _drafts,
    _expire,
    _run_row,
    _state,
    built,
    claimed,
)
from tests.integration.db.test_investigations import Inv, inv  # noqa: F401

require_database()
pytestmark = pytest.mark.integration

Answer = Callable[[Any], dict[str, Any] | str]
Compose = Callable[..., FixtureRunner]
"""Compose the fixture runner as ``cf``'s agent, answering with a script (the draft by default)."""


@pytest.fixture
def cf(inv: Inv) -> Inv:  # noqa: F811
    """The investigation environment, fresh for each test."""
    return inv


@pytest.fixture
async def runner(cf: Inv) -> AsyncIterator[Compose]:
    """Compose the fixture runner, answering with a given script, as ``cf``'s agent."""
    engine = agent_engine(target(cf.cluster, "spa_worker", DATABASE))

    def compose(
        answer: Answer = _draft, reads_type: type[PostgresAgentReads] = PostgresAgentReads
    ) -> FixtureRunner:
        def reads(authority: Any) -> PostgresAgentReads:
            return reads_type(engine, authority, clock=cf.ledger.clock)

        composed = FixtureRunner(cf.ledger, reads, FixtureChat(answer))
        cf.runner = composed
        return composed

    try:
        yield compose
    finally:
        await engine.dispose()


def _wrong_gross(facts: Any) -> dict[str, Any]:
    draft = _draft(facts)
    first = {**draft["claims"][0], "predicate": "different_gross"}
    return {**draft, "claims": [first, *draft["claims"][1:]]}


async def _run_event(cf: Inv, case_id: UUID) -> list[str]:
    return await cf.deliver(await cf.selected(case_id))


async def test_a_refused_draft_records_its_outcome_and_codes_once(cf: Inv, runner: Compose) -> None:
    composed = runner(_wrong_gross)
    r = await claimed(cf)
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("INCOMPLETE", "citation_invalid", False)
    row = await _run_row(cf, r)
    assert (row.runner_outcome, row.outcome_code, row.failure_codes) == (
        "incomplete", "citation_invalid", ["truth"],
    )  # fmt: skip
    assert (row.model, row.model_calls, row.tool_calls) == ("offline-fixture", 1, 3)
    assert (row.prompt_tokens, row.completion_tokens) == (900, 300)
    assert await _drafts(cf, r) == [] and composed.chat.calls == 1
    # The requester sees the safe reason and no content.
    body = (await cf.read(r.row.requester_oid, r.row.case_id)).json()
    assert (body["state"], body["reason_code"], body["content"]) == (
        "INCOMPLETE", "citation_invalid", None,
    )  # fmt: skip


async def test_an_off_schema_answer_records_model_malformed(cf: Inv, runner: Compose) -> None:
    runner(lambda facts: "not json")
    r = await claimed(cf)
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert await _state(cf, r) == ("INCOMPLETE", "model_malformed", False)
    row = await _run_row(cf, r)
    assert (row.runner_outcome, row.outcome_code, row.failure_codes) == (
        "incomplete", "model_malformed", ["schema"],
    )  # fmt: skip


async def test_new_failure_codes_leave_the_fake_close_and_its_qualification_unchanged(
    cf: Inv, runner: Compose
) -> None:
    # Fake mode first: no runner, nothing spent, no run row, and qualification admits it.
    cf.runner = None
    fake = await claimed(cf)
    assert await _run_event(cf, fake.row.case_id) == ["done"]
    assert await _state(cf, fake) == ("INCOMPLETE", "agent_not_available", False)
    assert await cf.sql("SELECT run_id FROM spa.agent_run") == []
    # A run the runner refused ends INCOMPLETE too, under its own code: never qualified.
    runner(_wrong_gross)
    refused = await claimed(cf, cf.cases_a[1].id)
    assert await _run_event(cf, refused.row.case_id) == ["done"]
    assert (await _state(cf, refused))[1] == "citation_invalid"
    engine = agent_engine(target(cf.cluster, "spa_worker", DATABASE))
    try:
        for r, expected in ((fake, QualificationScope), (refused, AgentRefusal)):
            found = await qualify(
                engine, TENANT_A, r.row.id, (r.row.requester_directory, r.row.requester_oid),
                clock=cf.ledger.clock,
            )  # fmt: skip
            assert isinstance(found, expected), found
        assert found is AgentRefusal.RUN_NOT_STARTED
    finally:
        await engine.dispose()


class _CountsCloses(Runs):
    """The ledger's runs, counting each close."""

    def __init__(self, base: Runs, seen: list[UUID]) -> None:
        super().__init__(base._ledger)
        self._seen = seen

    async def close(self, rid: UUID, *args: Any, **kwargs: Any) -> Any:
        self._seen.append(rid)
        return await super().close(rid, *args, **kwargs)


async def test_revocation_after_the_start_is_refused_once_with_one_ledger_close(
    cf: Inv, runner: Compose
) -> None:
    r = await claimed(cf)
    revoke = "UPDATE spa.membership SET revoked_at = now() WHERE subject_oid = :o"

    class RevokedAtFirstRead(PostgresAgentReads):
        # Revoked just after the fenced start: the first tool read finds it.
        revoked = False

        async def read(self, *args: Any, **kwargs: Any) -> Any:
            if not self.revoked:
                self.revoked = True
                await cf.sql(revoke, o=r.row.requester_oid)
            return await super().read(*args, **kwargs)

    composed = runner(reads_type=RevokedAtFirstRead)
    closes: list[UUID] = []
    cf.runs_wrap = lambda runs: _CountsCloses(runs, closes)
    try:
        assert await _run_event(cf, r.row.case_id) == ["refused"]  # this delivery, no retry
    finally:
        cf.runs_wrap = None
    assert closes == [r.rid]
    assert await _state(cf, r) == ("FAILED", "actor_revoked", False)  # the slot is free
    assert await _drafts(cf, r) == [] and composed.chat.calls == 0
    # Nothing was written under the revoked authority, the outcome included.
    assert (await _run_row(cf, r)).runner_outcome is None


class _CrashAfter:
    """The composed runner finishes, then the worker is lost before the ledger close."""

    def __init__(self, inner: FixtureRunner) -> None:
        self._inner = inner

    async def run(
        self, task: Task, rid: UUID, lease: Lease, taken: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        await self._inner.run(task, rid, lease, taken, request, runs)
        raise RuntimeError("worker lost")  # uncounted: the run event stays live


async def test_a_crash_after_the_candidate_never_resends_or_publishes(
    cf: Inv, runner: Compose
) -> None:
    composed = runner()
    r = await claimed(cf)
    cf.runner = _CrashAfter(composed)
    assert await _run_event(cf, r.row.case_id) == ["retry"]
    cf.runner = composed
    assert [d.status for d in await _drafts(cf, r)] == ["PENDING"]
    await _expire(cf, r)
    # The next delivery finds the run interrupted: it closes without the agent.
    assert await _run_event(cf, r.row.case_id) == ["done"]
    assert composed.chat.calls == 1
    assert await _state(cf, r) == ("FAILED", "run_interrupted", False)
    assert [d.status for d in await _drafts(cf, r)] == ["PENDING"]  # never published
    assert (await _run_row(cf, r)).runner_outcome == "drafted"  # the first record stands
    body = (await cf.read(r.row.requester_oid, r.row.case_id)).json()
    assert (body["state"], body["content"]) == ("FAILED", None)


async def test_a_lost_publishing_commit_replays_without_a_second_send(
    cf: Inv, runner: Compose
) -> None:
    composed = runner()
    r = await claimed(cf)
    failing = [True]

    def wrap(handler: Handler) -> Handler:
        if handler.event_type != RUN:
            return handler

        async def apply(task: Task, prepared: object, scope: Any) -> object:
            applied = await handler.apply(task, prepared, scope)
            if failing:
                failing.clear()
                raise RuntimeError("commit lost")  # everything in apply rolls back
            return applied

        return replace(handler, apply=apply)

    cf.wrap = wrap
    try:
        assert await _run_event(cf, r.row.case_id) == ["retry"]
    finally:
        cf.wrap = None
    await _expire(cf, r)
    assert await _run_event(cf, r.row.case_id) == ["done"]  # replays the recorded DRAFTED
    assert composed.chat.calls == 1
    assert await _state(cf, r) == ("DRAFTED", None, False)
    assert [d.status for d in await _drafts(cf, r)] == ["PUBLISHED"]
