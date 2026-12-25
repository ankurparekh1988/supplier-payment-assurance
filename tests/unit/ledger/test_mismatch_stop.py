"""The mismatch stop: an ordinary UNKNOWN leaves the month on; only the owner turns it back on."""

from collections.abc import Mapping
from datetime import timedelta
from typing import Any

import pytest

from spa.app.ai import GateRefusedError, RefusalReason
from spa.app.ledger_store import LedgerUnavailableError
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


async def test_stop_on_a_sent_reservation_is_one_transaction_with_one_switch() -> None:
    # The transport's best-effort UNKNOWN write failed, so the reservation is still SENT.
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    ledger = world.ledger()
    transact = ledger.store.transact
    transactions: list[object] = []

    async def counted(ops: Any) -> Any:
        transactions.append(ops)
        return await transact(ops)

    ledger.store.transact = counted  # type: ignore[method-assign]
    seq = _month(world.docs()).switch_seq
    assert await ledger.stop_for_mismatch(ticket.value, until=world.clock() + timedelta(seconds=90))
    docs = world.docs()
    assert Reservation.from_doc(docs[f"res:{ticket.value}"]).state is ResState.UNKNOWN
    month = _month(docs)
    # One transaction moves the liability and turns the month off, with exactly one switch.
    assert len(transactions) == 1
    assert (month.enabled, month.disabled_reason, month.switch_seq) == (
        False, "model_mismatch", seq + 1,
    )  # fmt: skip
    disables = [k for k, d in docs.items() if k.startswith("audit:") and d["action"] == "disable"]
    assert len(disables) == 1


async def test_stop_with_lost_acknowledgement_reads_back_without_a_second_transfer() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    seq, committed = _month(world.docs()).switch_seq, world.store.transactions
    world.store.fail_after_commit = True  # the stop commits, its acknowledgement is lost
    assert await world.ledger().stop_for_mismatch(
        ticket.value, until=world.clock() + timedelta(seconds=90)
    )
    docs = world.docs()
    assert Reservation.from_doc(docs[f"res:{ticket.value}"]).state is ResState.UNKNOWN
    # The retry read the stop back: one committed transfer, one switch.
    assert world.store.transactions == committed + 1
    assert _month(docs).switch_seq == seq + 1
    disables = [k for k, d in docs.items() if k.startswith("audit:") and d["action"] == "disable"]
    assert len(disables) == 1


async def test_month_already_disabled_keeps_its_reason_and_records_no_second_switch() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    await world.owner().disable()  # the owner's kill switch first
    seq = _month(world.docs()).switch_seq
    assert await world.ledger().stop_for_mismatch(
        ticket.value, until=world.clock() + timedelta(seconds=90)
    )
    month = _month(world.docs())
    assert (month.enabled, month.disabled_reason, month.switch_seq) == (False, "kill_switch", seq)


async def test_stop_write_failing_before_commit_is_retried_and_confirmed() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    seq, committed = _month(world.docs()).switch_seq, world.store.transactions

    def lost(ops: object) -> None:
        raise LedgerUnavailableError  # before the checks: nothing commits

    world.store.before_transact = lost
    assert await world.ledger().stop_for_mismatch(
        ticket.value, until=world.clock() + timedelta(seconds=90)
    )
    docs = world.docs()
    assert Reservation.from_doc(docs[f"res:{ticket.value}"]).state is ResState.UNKNOWN
    assert world.store.transactions == committed + 1
    month = _month(docs)
    assert (month.enabled, month.disabled_reason, month.switch_seq) == (
        False, "model_mismatch", seq + 1,
    )  # fmt: skip


async def test_stop_after_the_reconciler_made_it_unknown_still_disables_the_month() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    ledger = world.ledger()
    await ledger.unknown(ticket.value)  # the reconciler got there first
    before = Reservation.from_doc(world.docs()[f"res:{ticket.value}"])
    assert before.state is ResState.UNKNOWN
    assert await ledger.stop_for_mismatch(ticket.value, until=world.clock() + timedelta(seconds=90))
    docs = world.docs()
    after = Reservation.from_doc(docs[f"res:{ticket.value}"])
    assert (after.state, after.max_cost) == (ResState.UNKNOWN, before.max_cost)  # no second hold
    month = _month(docs)
    assert (month.enabled, month.disabled_reason) == (False, "model_mismatch")


async def test_persistent_stop_failure_returns_unconfirmed_within_the_deadline() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        assert await gate.mark_sent(ticket)
    ledger = world.ledger()
    world.store.unavailable = True
    assert not await ledger.stop_for_mismatch(
        ticket.value, until=world.clock() + timedelta(seconds=90)
    )
    world.store.unavailable = False
    # At the deadline no attempt starts at all.
    committed = world.store.transactions
    assert not await ledger.stop_for_mismatch(ticket.value, until=world.clock())
    assert world.store.transactions == committed
    assert _month(world.docs()).enabled  # never reported stopped, and never written
