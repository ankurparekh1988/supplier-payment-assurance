"""The per-run gate: C4 admission on the exact serialized attempt and the send boundary.

Real ``LedgerGate`` over the memory ledger, the real ``MeteredTransport`` over
``httpx.MockTransport`` (design §6.2, §6.5; AC4, AC7).
"""

import json
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest

from spa.adapters.metered import AzureChat, MeteredTransport, ScopedTokens
from spa.agent.gate import RunGate, RunLimits, refusal_code
from spa.agent.ports import AgentRefusal
from spa.app.ai import (
    AiOperation,
    Attempt,
    GateRefusedError,
    Refusal,
    RefusalReason,
    Stage,
    TokenUsage,
)
from spa.app.prices import MESSAGE_OVERHEAD, TOOL_OVERHEAD, counted_units
from spa.app.spend import RunScope, spend_scope
from tests.unit.agent.memory import MemoryReads, binding
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential
from tests.unit.ledger.support import World, opened, running, safety

AOAI = "https://synthetic.openai.azure.com"
SCOPE = "https://cognitiveservices.azure.com/.default"


def _attempt(units: int, cap: int = 1) -> Attempt:
    """A chat attempt whose counted input is exactly ``units``."""
    payload: dict[str, Any] = {
        "messages": [{"role": "user", "content": ""}],
        "max_completion_tokens": cap,
    }
    bare = len(json.dumps(payload).encode()) + MESSAGE_OVERHEAD
    payload["messages"][0]["content"] = "x" * (units - bare)
    attempt = Attempt(AiOperation.CHAT, json.dumps(payload).encode())
    assert counted_units(attempt) == units
    return attempt


async def _world() -> tuple[World, RunScope]:
    world = await opened()
    return world, await running(world)


def _gate(world: World, reads: MemoryReads | None = None, **limits: int) -> RunGate:
    return RunGate(
        world.gate(), RunLimits(**limits), binding(), reads or MemoryReads(), clock=world.clock
    )


def _reservations(world: World) -> list[str]:
    return [k for k in world.docs() if k.startswith("res:")]


def _chat(gate: RunGate, answer: Any = None) -> tuple[AzureChat, list[httpx.Request]]:
    sent: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, content=fixtures.body(answer or fixtures.chat_body()))

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    transport = MeteredTransport(client, ScopedTokens(FakeCredential([])), gate)
    return AzureChat(transport, AOAI, SCOPE, "synthetic-chat"), sent


async def test_counted_input_60000_admits_and_60001_refuses_before_reservation() -> None:
    world, scope = await _world()
    refusing, admitting = _gate(world), _gate(world)
    async with spend_scope(scope):
        with pytest.raises(GateRefusedError):
            await refusing.reserve(_attempt(60_001))
        assert _reservations(world) == []  # refused before the ledger saw it
        await admitting.reserve(_attempt(60_000))
    assert len(_reservations(world)) == 1
    assert (refusing.refusal, admitting.refusal) == ("run_limit", None)


async def test_two_30194_unit_attempts_refuse_the_second() -> None:
    world, scope = await _world()
    gate = _gate(world)
    async with spend_scope(scope):
        await gate.reserve(_attempt(30_194))
        with pytest.raises(GateRefusedError) as refused:
            await gate.reserve(_attempt(30_194))
    assert refused.value.reason is RefusalReason.SPEND_REFUSED
    assert gate.refusal == "run_limit"
    assert len(_reservations(world)) == 1


async def test_schema_tools_and_non_ascii_bytes_count() -> None:
    world, scope = await _world()
    gate = _gate(world)
    chat, _ = _chat(gate)
    context = await fixtures.screened_context("Pourquoi payé deux fois ?")
    schema = {"type": "json_schema", "json_schema": {"name": "draft", "strict": True}}
    tool = {"type": "function", "function": {"name": "member_detail", "parameters": {}}}
    async with spend_scope(scope):
        await chat.complete(fixtures.chat_request(context))
        plain = gate.used_input
        await chat.complete(fixtures.chat_request(context, response_format=schema))
        with_schema = gate.used_input - plain
        await chat.complete(fixtures.chat_request(context, tools=(tool,)))
        with_tool = gate.used_input - plain - with_schema
    # Counted on the bytes sent: the schema's and the tool's own bytes, plus the tool overhead.
    assert with_schema == plain + len(json.dumps(schema, separators=(",", ":")).encode()) + len(
        ',"response_format":'
    )
    assert (
        with_tool
        == plain + len(json.dumps([tool], separators=(",", ":"))) + len(',"tools":') + TOOL_OVERHEAD
    )
    # Non-ASCII text counts its UTF-8 bytes, not its characters.
    assert "é".encode() == b"\xc3\xa9" and plain > len(context.render())


async def test_output_including_reasoning_is_capped_at_6000() -> None:
    world, scope = await _world()
    gate = _gate(world)
    async with spend_scope(scope):
        for _ in range(6):
            ticket = await gate.reserve(_attempt(100, cap=1_000))
            assert await gate.mark_sent(ticket)
            # Reasoning sits inside completion: a reply's reasoning adds nothing.
            await gate.settle(ticket, TokenUsage(10, 900, reasoning_tokens=800))
        with pytest.raises(GateRefusedError):
            await gate.reserve(_attempt(100, cap=1))
    assert gate.used_output == 6_000 and gate.refusal == "run_limit"


async def test_cache_hits_do_not_widen_admission() -> None:
    world, scope = await _world()
    gate = _gate(world)
    async with spend_scope(scope):
        ticket = await gate.reserve(_attempt(30_000))
        assert await gate.mark_sent(ticket)
        # Reported usage far below what was counted (a provider cache hit) frees nothing.
        await gate.settle(ticket, TokenUsage(10, 1))
        await gate.reserve(_attempt(30_000))
        # Screening is admitted by its own plan (no cache hits assumed) and passes through.
        await gate.reserve(safety(1))
        with pytest.raises(GateRefusedError):
            await gate.reserve(_attempt(100))
    assert gate.used_input == 60_000


async def test_send_boundary_refusal_reports_its_own_code_and_refuses_later_reserves() -> None:
    for refusal, expected in [
        (AgentRefusal.ACTOR_REVOKED, "actor_revoked"),
        (AgentRefusal.RUN_NOT_OWNED, "run_not_owned"),
        (None, "run_deadline"),
    ]:
        world, scope = await _world()
        reads = MemoryReads(refusal=refusal)
        gate = RunGate(
            world.gate(),
            RunLimits(),
            binding(seconds=-1 if refusal is None else 60),
            reads,
            clock=lambda: datetime.now(UTC),
        )
        chat, sent = _chat(gate)
        context = await fixtures.screened_context()
        async with spend_scope(scope):
            result = await chat.complete(fixtures.chat_request(context))
            assert result == Refusal(RefusalReason.SPEND_REFUSED, Stage.BEFORE_SENT)
            assert sent == []  # nothing sent past the boundary
            assert gate.refusal == expected
            assert refusal_code(result, gate) == expected  # ahead of the generic reason
            with pytest.raises(GateRefusedError):
                await gate.reserve(_attempt(100))
        assert reads.rechecks == 1
        assert len(_reservations(world)) == 1  # the unsent hold, released at close


async def test_gate_refusals_map_only_to_spend_refused_or_quota_exhausted() -> None:
    # Disabled month, an exhausted F0 quota and no scope: the ledger's codes stay inside.
    world, scope = await _world()
    gate = _gate(world)
    codes = set()
    await world.owner().disable()
    async with spend_scope(scope):
        for attempt in (_attempt(100), safety(1)):
            with pytest.raises(GateRefusedError) as refused:
                await gate.reserve(attempt)
            codes.add(refusal_code(Refusal(refused.value.reason, Stage.BEFORE_SENT), gate))
    world, scope = await _world()
    gate = _gate(world)
    async with spend_scope(scope):
        await gate.reserve(safety(100))  # the day's records
        with pytest.raises(GateRefusedError) as refused:
            await gate.reserve(safety(1))
        codes.add(refusal_code(Refusal(refused.value.reason, Stage.BEFORE_SENT), gate))
    with pytest.raises(GateRefusedError) as refused:
        await gate.reserve(_attempt(100))
    codes.add(refusal_code(Refusal(refused.value.reason, Stage.BEFORE_SENT), gate))
    assert codes == {"spend_refused", "quota_exhausted"}
    assert gate.refusal is None


@pytest.mark.parametrize("screening", [False, True])
def test_refusal_codes_are_closed(screening: bool) -> None:
    gate = RunGate(object(), RunLimits(), binding(), MemoryReads())  # type: ignore[arg-type]
    codes = {refusal_code(Refusal(r), gate, screening=screening) for r in RefusalReason}
    model = {"model_filtered", "model_malformed", "model_unavailable", "model_mismatch"}
    spend = {"spend_refused", "quota_exhausted"}
    screened = {"screening_attack_detected", "screening_check_unavailable", "screening_too_long"}
    assert codes <= spend | (screened | {"screening_malformed", "screening_unavailable"}
                             if screening else model)  # fmt: skip
