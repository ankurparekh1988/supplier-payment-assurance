"""The response's model identity must be the pinned one, or the month stops (§6.4, AC7)."""

from datetime import timedelta
from typing import Any

import pytest

from spa.app.ai import ChatResult, Refusal, RefusalReason, Stage, TokenUsage
from spa.domain.ledger import Month, Reservation, ResState
from tests.unit.ai import fixtures
from tests.unit.ledger.mismatch import PINNED, answered
from tests.unit.ledger.support import opened, running

_MISSING = object()


def _body(model: Any) -> dict[str, Any]:
    body = fixtures.chat_body()
    if model is _MISSING:
        body.pop("model")
    else:
        body["model"] = model
    return body


@pytest.mark.parametrize(
    "model", [_MISSING, None, "gpt-4.1-mini-2025-04-14", PINNED.rsplit("-", 3)[0], PINNED + "x"]
)
async def test_mismatched_or_missing_model_holds_maximum_and_stops_the_month_with_audit(
    model: Any,
) -> None:
    world = await opened()
    scope = await running(world)
    result, tickets = await answered(world, scope, _body(model))
    assert result == Refusal(RefusalReason.MODEL_MISMATCH, Stage.AFTER_SENT)
    [ticket] = tickets.issued
    docs = world.docs()
    held = Reservation.from_doc(docs[f"res:{ticket.value}"])
    assert held.state is ResState.UNKNOWN  # the transport's best effort: the maximum is held
    month = Month.from_doc(docs["month:2026-12"])
    assert month.enabled  # nothing stops the month until the runner confirms
    until = world.clock() + timedelta(seconds=90)
    assert await tickets.gate.confirm_stop(ticket, until=until) is True
    docs = world.docs()
    month = Month.from_doc(docs["month:2026-12"])
    assert (month.enabled, month.disabled_reason) == (False, "model_mismatch")
    audits = [d for k, d in docs.items() if k.startswith("audit:") and d["action"] == "disable"]
    assert [a["detail"] for a in audits] == [{"reason": "model_mismatch", "seq": month.switch_seq}]
    assert Reservation.from_doc(docs[f"res:{ticket.value}"]).max_cost == held.max_cost


async def test_trusted_usage_with_malformed_output_still_settles() -> None:
    world = await opened()
    scope = await running(world)
    body = _body(PINNED)
    body["choices"][0]["finish_reason"] = "length"  # truncated: the output is refused
    result, tickets = await answered(world, scope, body)
    assert result == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)
    [ticket] = tickets.issued
    docs = world.docs()
    settled = Reservation.from_doc(docs[f"res:{ticket.value}"])
    assert (settled.state, settled.prompt_tokens, settled.completion_tokens) == (
        ResState.SETTLED, 40, 12
    )  # fmt: skip
    assert Month.from_doc(docs["month:2026-12"]).enabled
    # And the pinned identity is accepted.
    result, _ = await answered(world, scope, _body(PINNED))
    assert result == ChatResult("Synthetic answer.", (), TokenUsage(40, 12))
