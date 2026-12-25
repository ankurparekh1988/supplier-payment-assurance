"""The e2e launcher's offline worker: the real consumer and publication, a scripted model.

Test code only, reached through the launcher's ``/__e2e/work`` route and composed by the
database integration tests. Each investigation event goes through the real consumer,
handlers, fenced steps, evidence binding, runner, validator and renderer, on the
disposable database and an in-memory ledger. Only the model is scripted: by default it
answers with one fixed draft about the last flag it was shown, and the result is stamped
``offline-fixture`` so nobody can take it for a model's. A run that ends without a draft
records its outcome through the same fenced, write-once step a live run would use.
"""

import hashlib
import json
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import timedelta
from typing import Any, ClassVar
from uuid import UUID, uuid4

from spa.agent.gate import RunGate
from spa.agent.guard import ToolGuard, ToolLimits
from spa.agent.ports import AgentRefusal, RunBinding
from spa.agent.prompts import DIRECT
from spa.agent.runner import limits_for, run_investigation
from spa.app.ai import AiPorts, ChatRequest, ChatResult, TokenUsage
from spa.app.case_file import CaseFileSteps, RunRecord, StepOutcome
from spa.app.investigations import RunRequest, RunResult
from spa.app.queue import QueueMessage
from spa.app.spend import RunScope, spend_scope
from spa.app.spend_runs import Runs, Takeover
from spa.app.tasks import Consumer, Lease, StepRefusedError, Task, Timings
from spa.db.agent_session import PostgresAgentReads, agent_engine
from spa.db.case_file import PostgresCaseFiles
from spa.db.investigations import PostgresInvestigations, investigation_handlers
from spa.db.outbox import PostgresWorkerStore
from spa.domain.envelope import Envelope, seal
from spa.jobs import ledger_runs
from spa.testing.ai_fake import FakeEmbedder, FakePii, FakeShield
from tests.integration.db.case_env import GATE
from tests.integration.db.checkpoint_env import target
from tests.integration.db.ingest_env import DATABASE, Env
from tests.unit.ledger.support import WORKER, World, opened

MODEL = "offline-fixture"
"""What a scripted draft names as its model."""
_KEY = b"e2e-offline-envelope-key-32bytes"
_STEPS = CaseFileSteps(PostgresInvestigations.of, PostgresCaseFiles.of)


def _draft(facts: Any) -> dict[str, Any]:
    """A fixed ``draft/2`` about the last flag shown, naming it and its two payments.

    With more than one flag it also cites the first, so one reason appears twice, as it may
    in a real draft.
    """
    flag = facts["flags"][-1]
    a, b, case = flag["earlier"], flag["later"], facts["case"]["ref"]

    def pair(k: str, predicate: str, path: str) -> dict[str, Any]:
        values = [{"ref": a, "path": path}, {"ref": b, "path": path}]
        return {"id": k, "predicate": predicate, "subject": a, "object": b, "values": values}

    def flagged(k: str, ref: str) -> dict[str, Any]:
        ends = [{"ref": ref, "path": "earlier"}, {"ref": ref, "path": "later"}]
        return {"id": k, "predicate": "flagged_pair", "subject": ref, "object": None,
                "values": ends}  # fmt: skip

    first = [flagged("k6", facts["flags"][0]["ref"])] if len(facts["flags"]) > 1 else []
    return {
        "assessment": "possible_duplicate",
        "claims": [
            pair("k1", "same_gross", "gross"),
            pair("k2", "same_supplier_text", "supplier_text"),
            flagged("k3", flag["ref"]),
            pair("k4", "date_gap", "date"),
            {"id": "k5", "predicate": "case_status", "subject": case, "object": None,
             "values": [{"ref": case, "path": "status"}]},
            *first,
        ],
        "missing": [{"code": "invoice_reference", "subject": b}],
        "next_steps": [{"code": "request_invoice", "subject": b}],
        "reasoning": [
            {"code": "same_amount_and_supplier", "claims": ["k1", "k2"]},
            {"code": "flagged_by_rule", "claims": ["k3"]},
            *({"code": "flagged_by_rule", "claims": [c["id"]]} for c in first),
        ],
        "limitations": ["no_invoice_data"],
    }  # fmt: skip


Answer = Callable[[Any], dict[str, Any] | str]
"""What the scripted model answers for a request's facts: a draft, or raw text."""


class FixtureChat:
    """Answers every request from ``answer`` (the fixed draft by default); counts the calls."""

    synthetic: ClassVar[bool] = True

    def __init__(self, answer: Answer = _draft) -> None:
        self._answer = answer
        self.calls = 0

    async def complete(self, request: ChatRequest) -> ChatResult:
        assert request.facts is not None
        self.calls += 1
        found = self._answer(request.facts.value)
        content = found if isinstance(found, str) else json.dumps(found)
        return ChatResult(content, (), TokenUsage(900, 300, 120))


class FixtureRunner:
    """Runs the real runner over the scripted model, through the real fenced steps."""

    def __init__(
        self, world: World, reads: PostgresAgentReads, chat: FixtureChat | None = None
    ) -> None:
        self._world = world
        self._reads = reads
        self.chat = chat or FixtureChat()

    async def run(
        self, task: Task, rid: UUID, lease: Lease, takeover: Takeover, request: RunRequest,
        runs: Runs,
    ) -> RunResult:  # fmt: skip
        binding = await self._reads.bind_run(task, rid, lease.gen, takeover)
        if not isinstance(binding, RunBinding):
            return RunResult("INCOMPLETE", binding.value)
        record = _record(binding)
        started = await lease.fenced_step(lambda s: _STEPS.start(task, s, record))
        if started is not StepOutcome.STARTED:
            return RunResult("INCOMPLETE", started.value)
        limits = limits_for(DIRECT)
        gate = RunGate(runs.gate(), limits, binding, self._reads, clock=self._world.clock)
        guard = ToolGuard(binding, self._reads, ToolLimits(), clock=self._world.clock)
        ports = AiPorts(FakeShield(), FakePii(), FakeEmbedder(), self.chat)
        scope = RunScope(binding.tenant_id, rid, binding.outbox_id, lease.gen,
                         takeover.generation, lease.renew)  # fmt: skip
        async with spend_scope(scope):
            out = await run_investigation(binding, guard, ports, gate, lease, limits, DIRECT)
        if out.candidate is None:
            assert out.code is not None
            usage = replace(out.usage, model=MODEL if out.usage.model else None)
            try:
                closed = await lease.fenced_step(
                    lambda s: _STEPS.close(
                        task, s, rid, out.state, out.code or "", usage, out.failure_codes
                    )
                )
            except StepRefusedError:
                # Authority went: nothing is written, the ledger still closes, and the
                # consumer's own check finishes the run as revoked.
                return RunResult("INCOMPLETE", AgentRefusal.ACTOR_REVOKED.value)
            if closed is StepOutcome.NOT_OWNED:
                return RunResult("INCOMPLETE", closed.value)
            return RunResult(out.state.value, out.code)
        drafted = replace(out.candidate, model=MODEL)
        usage = replace(out.usage, model=MODEL)
        done = await lease.fenced_step(lambda s: _STEPS.candidate(task, s, rid, drafted, usage))
        if done is StepOutcome.DRAFTED:
            return RunResult("DRAFTED", None)
        return RunResult("INCOMPLETE", done.value)


def _record(b: RunBinding) -> RunRecord:
    return RunRecord(
        tenant_id=b.tenant_id, investigation_id=b.investigation_id, run_no=b.run_no,
        attempt=b.attempt, run_id=b.run_id, case_id=b.case_id, revision_no=b.revision_no,
        requester_directory=b.requester_directory, requester_oid=b.requester_oid,
        case_status=b.status, case_version=b.case_version, build_id=b.build_id,
        build_generation=b.build_generation, ledger_generation=b.ledger_generation,
        # Nothing is approved here: a synthetic digest, unique to the run.
        approval_digest=hashlib.sha256(f"e2e:{b.run_id}".encode()).hexdigest(),
        prompt_version=DIRECT.version, deployment=MODEL, restricted_class=b.restricted_class,
    )  # fmt: skip


class _NoQueue:
    """The queue port with nothing behind it: events are handed over directly."""

    async def receive(self, limit: int, visibility: timedelta) -> list[QueueMessage]:
        return []

    async def send(self, body: str, ttl: timedelta) -> None:
        return None

    async def hide(self, message: QueueMessage, visibility: timedelta) -> QueueMessage:
        return message

    async def delete(self, message: QueueMessage) -> None:
        return None


@asynccontextmanager
async def _stores(world: World) -> AsyncIterator[tuple[Any, Any, str]]:
    yield world.store, world.snaps, WORKER


async def work(env: Env, *, agent: bool) -> list[str]:
    """Handle every waiting investigation event until none is left.

    Args:
        env (Env): The disposable database.
        agent (bool): Whether an agent is composed; without one a run ends
            ``INCOMPLETE(agent_not_available)``, as the product's does today.

    Returns:
        list[str]: The consumer's outcome for each event, in order.
    """
    world = await opened()
    ledger = ledger_runs(lambda: _stores(world), clock=world.clock)
    assert ledger is not None
    engine = agent_engine(target(env.cluster, "spa_worker", DATABASE))
    store = PostgresWorkerStore(env.worker)
    handled: list[str] = []
    try:
        async with ledger() as runs:
            reads = PostgresAgentReads(engine, runs, clock=world.clock)
            runner = FixtureRunner(world, reads) if agent else None
            handlers = investigation_handlers(store, ledger, None, runner=runner)
            consumer = Consumer(store, _NoQueue(), _KEY, handlers, GATE, Timings())
            # Claiming a request selects its run event, so look again after each round.
            for _ in range(3):
                waiting = await _waiting(env)
                if not waiting:
                    break
                for event in waiting:
                    message = QueueMessage(str(uuid4()), "r", seal(event, _KEY), 1)
                    handled.append(await consumer.handle(message))
    finally:
        await engine.dispose()
    return handled


async def _waiting(env: Env) -> list[Envelope]:
    rows = await env.sql(
        "SELECT o.* FROM spa.outbox o JOIN spa.investigation i ON i.selected_outbox_id = o.id "
        "WHERE i.in_flight ORDER BY o.created_at, o.id"
    )
    return [
        Envelope(r.id, r.tenant_id, r.event_type, r.dedup_key, r.created_at, r.replay_count)
        for r in rows
    ]
