"""The runner's controlled closes: every named failure ends in a code, never a raw exception.

An empty read, a recheck that raises or a mismatch stop the ledger refuses each close
the run with a closing code. The stop's liability and the month's switch stand, and nothing
more is sent. The run reports calls dispatched apart from the attempts its limits count.
Authority lost, or the deadline passed, during a token wait sends nothing.
"""

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any

import pytest

from spa.adapters.metered import CHAT_PATH, PII_PATH, SHIELD_PATH
from spa.agent.gate import RunLimits
from spa.agent.ports import AgentRefusal, RunBinding
from spa.agent.prompts import A5, DIRECT
from spa.agent.runner import RunOutput
from spa.app.ai import Ticket
from spa.app.ledger_store import LedgerUnavailableError
from spa.app.spend import Refused
from spa.domain.ledger import Reservation, ResState
from spa.domain.states import InvestigationState
from tests.unit.agent.memory import MemoryReads
from tests.unit.agent.rig import Rig, answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD
from tests.unit.ai import fixtures

INCOMPLETE, FAILED = InvestigationState.INCOMPLETE, InvestigationState.FAILED


def _closed(out: RunOutput, state: InvestigationState, code: str) -> None:
    assert (out.state, out.code) == (state, code), (out.state, out.code, out.failure_codes)
    assert out.candidate is None


def _chat_states(r: Rig) -> list[str]:
    return sorted(d["state"] for d in r.reservations() if d["operation"] == "chat")


def _month(r: Rig) -> dict[str, Any]:
    [month] = [d for k, d in r.world.docs().items() if k.startswith("month:")]
    return dict(month)


def _mismatched() -> dict[str, Any]:
    # Call 1 answers as another model: the transport holds it UNKNOWN at its maximum.
    other = {**fixtures.chat_body(), "model": "another-model"}
    other["choices"][0]["message"] = calls(tool_call())["choices"][0]["message"]
    return other


@dataclass
class RaisingRecheck(MemoryReads):
    """Reads whose recheck before screening raises, as a lost connection would."""

    async def recheck(self, scope: RunBinding) -> AgentRefusal | None:
        await super().recheck(scope)
        raise ConnectionError("synthetic: the database went away")


async def test_an_empty_case_read_closes_tool_failed() -> None:
    # Two rows are the guard's own row_limit; none got past it as a raw exception.
    r = await rig(answer(GOOD), reads=MemoryReads().with_rows("get_case", []))
    out = await r.run(DIRECT)
    _closed(out, INCOMPLETE, "tool_failed")
    assert r.requests == [] and r.reservations() == []


async def test_a_lookup_without_exactly_one_row_closes_tool_failed_after_call_1() -> None:
    reads = MemoryReads().with_rows("member_detail", [])
    r = await rig(calls(tool_call()), answer(GOOD), reads=reads)
    out = await r.run(A5)
    _closed(out, INCOMPLETE, "tool_failed")
    assert len(r.sent(CHAT_PATH)) == 1  # call 2 never sent
    assert _chat_states(r) == ["SETTLED"]  # call 1's liability is kept


async def test_a_raising_recheck_before_screening_closes_tool_failed() -> None:
    r = await rig(answer(GOOD), reads=RaisingRecheck())
    out = await r.run(DIRECT)
    _closed(out, INCOMPLETE, "tool_failed")
    assert r.requests == [] and r.reservations() == []


async def test_a_refused_mismatch_stop_closes_model_mismatch_with_the_stop_kept() -> None:
    r = await rig(_mismatched(), answer(GOOD))
    stop = r.recorder.gate.confirm_stop

    async def refused_after_stop(ticket: Ticket, *, until: datetime) -> bool:
        await stop(ticket, until=until)  # the stop commits, then the ledger refuses
        raise Refused("state")

    r.recorder.gate.confirm_stop = refused_after_stop  # type: ignore[method-assign]
    out = await r.run(A5)
    _closed(out, INCOMPLETE, "model_mismatch")
    assert out.stop_confirmed is False  # never read back, so never reported as confirmed
    assert len(r.sent(CHAT_PATH)) == 1
    assert _chat_states(r) == ["UNKNOWN"]  # the liability stays held at its maximum
    month = _month(r)
    assert (month["enabled"], month["disabled_reason"]) == (False, "model_mismatch")


async def test_a_stop_that_cannot_be_written_sends_nothing_more_and_keeps_the_liability() -> None:
    r = await rig(_mismatched(), answer(GOOD))
    stop = r.recorder.gate.confirm_stop

    async def unreachable(ticket: Ticket, *, until: datetime) -> bool:
        r.world.store.unavailable = True
        try:
            return await stop(ticket, until=until)
        finally:
            r.world.store.unavailable = False

    r.recorder.gate.confirm_stop = unreachable  # type: ignore[method-assign]
    out = await r.run(A5)
    _closed(out, INCOMPLETE, "model_mismatch")
    assert out.stop_confirmed is False
    assert len(r.sent(CHAT_PATH)) == 1 and _chat_states(r) == ["UNKNOWN"]


async def test_usage_reports_dispatched_calls_apart_from_attempts() -> None:
    @dataclass
    class RevokedAfterLookup(MemoryReads):
        async def read(self, scope: Any, template: str | None, args: Any, cap: int) -> Any:
            found = await super().read(scope, template, args, cap)
            if template == "member_detail":
                self.refusal = AgentRefusal.ACTOR_REVOKED
            return found

    r = await rig(calls(tool_call()), answer(GOOD), reads=RevokedAfterLookup())
    out = await r.run(A5)
    _closed(out, FAILED, "actor_revoked")
    # Call 2 was attempted and refused at its send boundary: one call went out.
    assert (out.usage.model_attempts, out.usage.model_calls) == (2, 1)
    assert len(r.sent(CHAT_PATH)) == 1


async def test_the_call_limit_counts_attempts_whatever_was_dispatched() -> None:
    r = await rig(calls(tool_call()), answer(GOOD))
    out = await r.run(A5, limits=RunLimits(model_calls=1))
    _closed(out, INCOMPLETE, "model_limit")
    assert (out.usage.model_attempts, out.usage.model_calls) == (1, 1)
    assert len(r.sent(CHAT_PATH)) == 1


async def test_revocation_during_a_token_wait_sends_nothing() -> None:
    reads = MemoryReads()
    r = await rig(answer(GOOD), reads=reads)
    waits: list[int] = []

    def revoke() -> None:
        waits.append(1)
        if len(waits) == 3:  # the chat call's wait: Shield and PII went out
            reads.refusal = AgentRefusal.ACTOR_REVOKED

    r.on_token = revoke
    out = await r.run(DIRECT)
    _closed(out, FAILED, "actor_revoked")
    assert (len(r.sent(SHIELD_PATH)), len(r.sent(PII_PATH)), len(r.sent(CHAT_PATH))) == (1, 1, 0)
    assert _chat_states(r) == ["RESERVED"]  # unsent: the close releases it
    assert out.usage.model_calls == 0


async def test_revocation_between_shield_and_pii_stops_pii() -> None:
    reads = MemoryReads()
    r = await rig(answer(GOOD), reads=reads)
    waits: list[int] = []

    def revoke() -> None:
        waits.append(1)
        if len(waits) == 2:  # PII's wait, after Shield went out
            reads.refusal = AgentRefusal.ACTOR_REVOKED

    r.on_token = revoke
    out = await r.run(DIRECT)
    _closed(out, FAILED, "actor_revoked")
    assert (len(r.sent(SHIELD_PATH)), len(r.sent(PII_PATH)), len(r.sent(CHAT_PATH))) == (1, 0, 0)


async def test_the_deadline_passing_during_a_token_wait_sends_nothing() -> None:
    r = await rig(answer(GOOD))
    waits: list[int] = []

    def late() -> None:
        waits.append(1)
        if len(waits) == 3:  # the chat call's wait: the run's own deadline passes
            r.world.clock.now = r.binding.dispatch_deadline + timedelta(seconds=1)

    r.on_token = late
    out = await r.run(DIRECT)
    _closed(out, INCOMPLETE, "run_deadline")
    assert len(r.sent(CHAT_PATH)) == 0 and _chat_states(r) == ["RESERVED"]


async def test_confirm_stop_uses_the_current_chat_ticket_after_a_failed_unknown_write() -> None:
    wrong = answer(GOOD)
    wrong["model"] = "gpt-4o-2024-08-06"  # another model: the month must stop
    r = await rig(calls(tool_call()), wrong)
    chats: list[int] = []

    def on_send(request: Any) -> None:
        if request.url.path.lstrip("/") == CHAT_PATH:
            chats.append(1)
            if len(chats) == 2:
                # The transport's best-effort UNKNOWN write after this reply is lost.
                def lost(ops: object) -> None:
                    raise LedgerUnavailableError

                r.world.store.before_transact = lost

    r.on_send = on_send
    out = await r.run(A5)
    assert (out.code, out.stop_confirmed) == ("model_mismatch", True)
    chat_rows = {
        d["id"]: Reservation.from_doc(d) for d in r.reservations() if d["operation"] == "chat"
    }
    assert r.gate.chat_ticket is not None
    current = chat_rows.pop(r.gate.chat_ticket.value)
    [earlier] = chat_rows.values()
    assert earlier.state is ResState.SETTLED  # the earlier A5 call keeps its settlement
    assert current.state is ResState.UNKNOWN  # the stop moved the current ticket, not another
    month = r.world.docs()["month:2026-12"]
    assert (month["enabled"], month["disabled_reason"]) == (False, "model_mismatch")


@pytest.mark.parametrize("finish", [[], {}])
@pytest.mark.parametrize("on_call", [1, 2])
async def test_a_mismatch_with_a_malformed_finish_still_stops_the_month(
    finish: object, on_call: int
) -> None:
    first, second = calls(tool_call()), answer(GOOD)
    wrong = first if on_call == 1 else second
    wrong["model"] = "gpt-4o-2024-08-06"
    wrong["choices"][0]["finish_reason"] = finish
    r = await rig(first, second)
    out = await r.run(A5)
    assert (out.code, out.stop_confirmed, out.candidate) == ("model_mismatch", True, None)
    assert len(r.sent(CHAT_PATH)) == on_call  # nothing sent after the mismatch
    assert r.gate.chat_ticket is not None
    held = Reservation.from_doc(r.world.docs()[f"res:{r.gate.chat_ticket.value}"])
    assert held.state is ResState.UNKNOWN
    month = r.world.docs()["month:2026-12"]
    assert (month["enabled"], month["disabled_reason"]) == (False, "model_mismatch")
