"""The mismatch stop: an ordinary UNKNOWN leaves the month on; only the owner turns it back on."""

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import pytest

from spa.app.ai import GateRefusedError, RefusalReason
from spa.app.spend import spend_scope
from spa.app.spend_owner import NotOwnerError
from spa.domain.ledger import Month, Reservation, ResState
from tests.unit.ai import fixtures
from tests.unit.ledger.mismatch import answered
from tests.unit.ledger.support import chat, opened, running


def _month(docs: Mapping[str, Mapping[str, Any]]) -> Month:
    return Month.from_doc(docs["month:2026-12"])


async def test_ordinary_unknown_leaves_the_month_enabled() -> None:
    world = await opened()
    scope = await running(world)
    # A reply without trustworthy usage is held UNKNOWN at its maximum, as before.
    body = fixtures.chat_body(usage={"prompt_tokens": 1})
    body["model"] = "gpt-5.4-mini-2026-03-17"
    result, tickets = await answered(world, scope, body)
    assert getattr(result, "reason", None) is RefusalReason.MALFORMED
    [ticket] = tickets.issued
    docs = world.docs()
    assert Reservation.from_doc(docs[f"res:{ticket.value}"]).state is ResState.UNKNOWN
    month = _month(docs)
    assert (month.enabled, month.disabled_reason) == (True, None)


async def test_only_the_owner_enable_path_restores_the_month() -> None:
    world = await opened()
    scope = await running(world)
    body = fixtures.chat_body()
    body.pop("model")  # no model at all
    result, tickets = await answered(world, scope, body)
    assert getattr(result, "reason", None) is RefusalReason.MODEL_MISMATCH
    [ticket] = tickets.issued
    until = world.clock() + timedelta(seconds=90)
    assert await tickets.gate.confirm_stop(ticket, until=until)
    # Confirming again changes nothing and records no second switch.
    seq = _month(world.docs()).switch_seq
    assert await tickets.gate.confirm_stop(ticket, until=until)
    assert _month(world.docs()).switch_seq == seq
    # Nothing on the worker's path spends or turns it back on.
    with pytest.raises(GateRefusedError):
        async with spend_scope(scope):
            await world.gate().reserve(chat())
    with pytest.raises(NotOwnerError):
        await world.owner(caller="worker-oid").enable("2026-12")
    assert not _month(world.docs()).enabled
    assert (await world.snapshotter().run()).status == "OK"
    await world.owner().enable("2026-12")
    month = _month(world.docs())
    assert (month.enabled, month.disabled_reason) == (True, None)
