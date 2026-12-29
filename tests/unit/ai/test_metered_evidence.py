"""What a metered call leaves as evidence: a masked call reference, finish and reasoning.

Every reserved call is traced by a reference derived from its reservation ticket, so the
owner can match it to the ledger snapshot privately. Codes and counts only; an absent
value is logged as unknown, never as zero.
"""

import json
import logging
import re
from typing import Any

import httpx
import pytest

from spa.adapters.metered import azure_clients
from spa.app.ai import AiOperation, RefusalReason, Stage, call_ref, call_trail
from spa.app.spend import spend_scope
from spa.domain.ledger import Reservation, ResState
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential
from tests.unit.ledger.mismatch import CONFIG, Tickets
from tests.unit.ledger.support import opened, running

TOOL = {"type": "function", "function": {"name": "f", "parameters": {"type": "object"}}}


def _fields(caplog: pytest.LogCaptureFixture) -> dict[str, str]:
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ai.call ")]
    return dict(re.findall(r"(\w+)=(\S+)", line))


async def _call(
    response: httpx.Response, *, enable: bool = True, **request: Any
) -> tuple[Any, Tickets, list[Any], list[dict[str, Any]], Any]:
    world = await opened(enable=enable)
    scope = await running(world) if enable else None
    tickets = Tickets(world.gate())
    sent: list[dict[str, Any]] = []

    def respond(req: httpx.Request) -> httpx.Response:
        sent.append(json.loads(req.content))
        return response

    transport = httpx.MockTransport(respond)
    async with azure_clients(CONFIG, FakeCredential([]), transport=transport) as ports_for:
        ports = ports_for(tickets)
        context = await fixtures.screened_context()
        with call_trail() as trail:
            if scope is None:
                result = await ports.chat.complete(fixtures.chat_request(context, **request))
            else:
                async with spend_scope(scope):
                    result = await ports.chat.complete(fixtures.chat_request(context, **request))
    return result, tickets, list(trail), sent, world


def _ok(body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(200, content=fixtures.body(body))


async def test_call_ref_is_derived_from_the_reservation_ticket(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spa.ai")
    _, tickets, trail, _, _ = await _call(_ok(fixtures.chat_body()))
    [ticket] = tickets.issued
    [trace] = trail
    assert (trace.call_ref, trace.operation) == (call_ref(ticket.value), AiOperation.CHAT)
    assert re.fullmatch(r"[0-9a-f]{16}", trace.call_ref)
    assert ticket.value not in trace.call_ref
    assert _fields(caplog)["call_ref"] == trace.call_ref


async def test_refusal_before_reservation_adds_no_call_trace(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.INFO, logger="spa.ai")
    result, tickets, trail, sent, _ = await _call(_ok(fixtures.chat_body()), enable=False)
    assert getattr(result, "reason", None) is RefusalReason.SPEND_REFUSED
    assert (tickets.issued, trail, sent) == ([], [], [])
    assert _fields(caplog)["call_ref"] == "None"


@pytest.mark.parametrize(
    ("finish", "expected"),
    [("stop", "stop"), ("length", "length"), ("content_filter", "content_filter"),
     ("weird", "other"), (None, "None")],
)  # fmt: skip
async def test_finish_codes_are_bounded(
    caplog: pytest.LogCaptureFixture, finish: str | None, expected: str
) -> None:
    caplog.set_level(logging.INFO, logger="spa.ai")
    body = fixtures.chat_body()
    body["choices"][0]["finish_reason"] = finish
    await _call(_ok(body))
    assert _fields(caplog)["finish"] == expected


async def test_tool_calls_is_a_finish_code(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.INFO, logger="spa.ai")
    call = {"id": "call_f", "type": "function", "function": {"name": "f", "arguments": "{}"}}
    body = fixtures.chat_body(content=None, finish="tool_calls", tool_calls=[call])
    result, *_ = await _call(_ok(body), tools=(TOOL,))
    assert result.tool_calls
    assert _fields(caplog)["finish"] == "tool_calls"


@pytest.mark.parametrize(("details", "expected"), [({"reasoning_tokens": 7}, "7"), (None, "None")])
async def test_reasoning_tokens_are_logged_or_unknown(
    caplog: pytest.LogCaptureFixture, details: dict[str, int] | None, expected: str
) -> None:
    caplog.set_level(logging.INFO, logger="spa.ai")
    usage: dict[str, Any] = {"prompt_tokens": 40, "completion_tokens": 12}
    if details is not None:
        usage["completion_tokens_details"] = details
    await _call(_ok(fixtures.chat_body(usage=usage)))
    assert _fields(caplog)["reasoning_tokens"] == expected


@pytest.mark.parametrize("effort", ["low", None])
async def test_reasoning_effort_is_sent_when_set_and_absent_otherwise(effort: str | None) -> None:
    _, _, _, [payload], _ = await _call(_ok(fixtures.chat_body()), reasoning_effort=effort)
    assert payload.get("reasoning_effort") == effort
    assert ("reasoning_effort" in payload) is (effort is not None)


async def test_reasoning_effort_must_be_a_string_or_none() -> None:
    context = await fixtures.screened_context()
    with pytest.raises(TypeError):
        fixtures.chat_request(context, reasoning_effort=1)


async def test_ports_factory_builds_one_transport_per_gate_on_one_client() -> None:
    world = await opened()
    transport = httpx.MockTransport(lambda _: _ok(fixtures.chat_body()))
    async with azure_clients(CONFIG, FakeCredential([]), transport=transport) as ports_for:
        first, second = ports_for(Tickets(world.gate())), ports_for(Tickets(world.gate()))
    one, two = first.chat._transport, second.chat._transport  # type: ignore[attr-defined]
    assert one is not two
    assert one._gate is not two._gate
    assert one._client is two._client


@pytest.mark.parametrize(
    ("status", "reason"),
    [(400, RefusalReason.REJECTED), (429, RefusalReason.THROTTLED),
     (500, RefusalReason.CHECK_UNAVAILABLE)],
)  # fmt: skip
async def test_http_errors_after_sent_leave_the_reservation_unknown(
    status: int, reason: RefusalReason
) -> None:
    result, tickets, _, _, world = await _call(httpx.Response(status, content=b"{}"))
    assert (result.reason, result.stage) == (reason, Stage.AFTER_SENT)  # model_unavailable
    [ticket] = tickets.issued
    held = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert held.state is ResState.UNKNOWN  # held at its maximum; the session must end


async def test_truncation_with_trusted_usage_settles_and_is_malformed() -> None:
    result, tickets, _, _, world = await _call(_ok(fixtures.chat_body(finish="length")))
    assert getattr(result, "reason", None) is RefusalReason.MALFORMED
    [ticket] = tickets.issued
    held = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert held.state is ResState.SETTLED


@pytest.mark.parametrize("finish", [[], {}, ["stop"], {"x": 1}, 3, True])
@pytest.mark.parametrize("model", ["gpt-4o-2024-08-06", None])
async def test_a_wrong_or_missing_model_is_a_mismatch_whatever_the_finish(
    caplog: pytest.LogCaptureFixture, finish: object, model: str | None
) -> None:
    caplog.set_level(logging.INFO, logger="spa.ai")
    body = fixtures.chat_body()
    body["choices"][0]["finish_reason"] = finish
    if model is None:
        body.pop("model")
    else:
        body["model"] = model
    result, tickets, _, _, world = await _call(_ok(body))
    assert getattr(result, "reason", None) is RefusalReason.MODEL_MISMATCH
    [ticket] = tickets.issued
    held = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert held.state is ResState.UNKNOWN  # held at its maximum, never settled
    assert _fields(caplog)["finish"] == "other"


@pytest.mark.parametrize("finish", [[], {}])
async def test_a_matching_model_with_a_malformed_finish_still_settles(finish: object) -> None:
    body = fixtures.chat_body()
    body["choices"][0]["finish_reason"] = finish
    result, tickets, _, _, world = await _call(_ok(body))
    assert getattr(result, "reason", None) is RefusalReason.MALFORMED
    [ticket] = tickets.issued
    assert Reservation.from_doc(world.docs()[f"res:{ticket.value}"]).state is ResState.SETTLED
