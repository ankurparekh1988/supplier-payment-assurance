"""The runner's authority: rechecked before screening and at every send boundary (AC7).

The binding is rechecked once before screening, then the run's gate rechecks at each
metered send after the token wait. No read or recheck is open while a request is out.
"""

from dataclasses import dataclass
from typing import Any

import httpx

from spa.adapters.metered import CHAT_PATH
from spa.agent.ports import AgentRefusal, Rows, RunBinding, Scope
from spa.agent.prompts import A5, DIRECT
from spa.app.spend_runs import Runs
from spa.domain.states import InvestigationState
from tests.unit.agent.memory import MemoryReads
from tests.unit.agent.rig import answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD
from tests.unit.ledger.support import TENANT


@dataclass
class Journaled(MemoryReads):
    """Reads that journal each recheck and read, and count those open."""

    journal: list[str] | None = None
    open: int = 0

    async def recheck(self, scope: RunBinding) -> AgentRefusal | None:
        self.open += 1
        try:
            if self.journal is not None:
                self.journal.append("recheck")
            return await super().recheck(scope)
        finally:
            self.open -= 1

    async def read(
        self, scope: Scope, template: str | None, args: Any, cap: int
    ) -> Rows | AgentRefusal:
        self.open += 1
        try:
            return await super().read(scope, template, args, cap)
        finally:
            self.open -= 1


async def test_recheck_precedes_screening_and_each_dispatch() -> None:
    reads = Journaled()
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    reads.journal = r.journal
    out = await r.run(A5)
    assert out.state is InvestigationState.DRAFTED
    sends = [i for i, step in enumerate(r.journal) if step.startswith("send:")]
    assert len(sends) == 4  # Shield, PII, call 1, call 2
    # The send-boundary recheck comes after the token wait, right before each send.
    assert all(r.journal[i - 1] == "recheck" for i in sends)
    # And one more before screening is admitted, ahead of the first external step.
    first = r.journal.index("external_send")
    assert r.journal[:first] == ["recheck"]


async def test_revocation_between_a5_calls_stops_call_2() -> None:
    @dataclass
    class RevokedAfterLookup(MemoryReads):
        async def read(
            self, scope: Scope, template: str | None, args: Any, cap: int
        ) -> Rows | AgentRefusal:
            found = await super().read(scope, template, args, cap)
            if template == "member_detail":
                self.refusal = AgentRefusal.ACTOR_REVOKED  # revoked once the lookup returned
            return found

    r = await rig(calls(tool_call()), answer(GOOD), reads=RevokedAfterLookup())
    out = await r.run(A5)
    assert (out.state, out.code) == (InvestigationState.FAILED, "actor_revoked")
    assert len(r.sent(CHAT_PATH)) == 1 and out.candidate is None
    chat = [d for d in r.reservations() if d["operation"] == "chat"]
    # Call 1's liability is kept settled; call 2's hold was never sent.
    assert sorted(d["state"] for d in chat) == ["RESERVED", "SETTLED"]


async def test_no_postgres_connection_is_held_across_a_send() -> None:
    reads = Journaled()
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    held: list[int] = []

    def on_send(request: httpx.Request) -> None:
        held.append(reads.open)

    r.on_send = on_send
    assert (await r.run(A5)).state is InvestigationState.DRAFTED
    assert held == [0, 0, 0, 0]


async def test_stale_owner_metered_attempt_is_refused() -> None:
    reads = Journaled()
    r = await rig(answer(GOOD), reads=reads)

    @dataclass
    class TakenOver(Journaled):
        async def recheck(self, scope: RunBinding) -> AgentRefusal | None:
            if self.rechecks == 0:  # a newer lease takes the run over before screening
                runs = Runs(r.world.ledger())
                await runs.take_over(r.scope.run_id, TENANT, r.scope.outbox_id, 2)
            return await super().recheck(scope)

    r.reads = TakenOver()
    out = await r.run(DIRECT)
    assert out.state is InvestigationState.INCOMPLETE and out.code == "spend_refused"
    assert r.requests == [] and r.reservations() == []
