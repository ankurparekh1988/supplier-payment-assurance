"""Dispatch is fenced on every attempt; only the live invocation's reply settles UNKNOWN."""

import asyncio
from typing import Any

import pytest

from spa.app.ai import GateRefusedError, TokenUsage
from spa.app.spend import SELFTEST_PURPOSE, DirectScope, Refused, RunScope, spend_scope
from spa.domain.ledger import Allocation, Month, Reservation, ResState, Run
from tests.unit.ledger.support import (
    OTHER_TENANT,
    Lease,
    World,
    chat,
    embed,
    opened,
    running,
    safety,
)

DIRECT = DirectScope("query_embedding")


def res(world: World, ticket_value: str) -> Reservation:
    return Reservation.from_doc(world.docs()[f"res:{ticket_value}"])


async def test_confirmation_after_the_run_deadline_never_sends() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        world.clock.advance(seconds=89)
        ticket = await gate.reserve(chat())
        world.store.before_transact = lambda ops: world.clock.advance(seconds=2)
        assert await gate.mark_sent(ticket) is False  # confirmed at +91 s: too late
    held = res(world, ticket.value)
    assert held.state is ResState.SENT  # the liability stays held for the reconciler
    assert Run.from_doc(world.docs()[f"devrun:{scope.run_id}"]).open == held.max_cost


async def test_the_lease_is_renewed_before_every_send_attempt() -> None:
    world = await opened()
    lease = Lease()
    scope = await running(world, lease=lease)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())

        def conflict_and_lose(ops: Any) -> None:
            world.store.tamper("month:2026-12", day=world.docs()["month:2026-12"]["day"])
            lease.lost = True

        world.store.before_transact = conflict_and_lose
        assert await gate.mark_sent(ticket) is False
    assert lease.renewals == 2
    assert res(world, ticket.value).state is ResState.RESERVED


async def test_scope_exit_while_renewal_waits_refuses() -> None:
    world = await opened()
    base = await running(world)
    entered, release = asyncio.Event(), asyncio.Event()

    async def slow_renew() -> None:
        entered.set()
        await release.wait()

    scope = RunScope(
        base.tenant_id, base.run_id, base.outbox_id, base.lease_gen, base.generation, slow_renew
    )
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        sending = asyncio.create_task(gate.mark_sent(ticket))
        await entered.wait()
    release.set()  # the parent scope has exited by now
    assert await sending is False
    assert res(world, ticket.value).state is ResState.RESERVED


async def test_another_scopes_ticket_is_refused() -> None:
    world = await opened()
    mine = await running(world)
    theirs = await running(world, tenant=OTHER_TENANT)
    gate = world.gate()
    async with spend_scope(mine):
        ticket = await gate.reserve(chat())
        async with spend_scope(theirs):
            assert await gate.mark_sent(ticket) is False
    assert res(world, ticket.value).state is ResState.RESERVED


async def test_a_quota_row_removed_after_reserve_refuses_dispatch() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(2))
        world.store.delete("quota:language:2026-12")
        assert await gate.mark_sent(ticket) is False
    assert res(world, ticket.value).state is ResState.RESERVED


async def test_the_selftest_purpose_never_dispatches() -> None:
    world = await opened()
    async with spend_scope(DirectScope(SELFTEST_PURPOSE)):
        with pytest.raises(GateRefusedError):
            await world.gate().reserve(embed())
        res_id = await world.ledger().reserve(embed())  # the selftest's own path
    fingerprint = res(world, res_id).fingerprint
    ledger = world.ledger()
    assert await ledger.dispatch(res_id, DirectScope(SELFTEST_PURPOSE), fingerprint, "h") is False
    assert res(world, res_id).state is ResState.RESERVED


async def test_an_exited_invocation_cannot_settle_unknown_for_less() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
        await gate.unknown(ticket)
    with pytest.raises(Refused, match="not_live"):
        await gate.settle(ticket, TokenUsage(1))  # the invocation is over
    async with spend_scope(DIRECT):  # a later invocation on the same gate
        with pytest.raises(Refused, match="not_live"):
            await gate.settle(ticket, TokenUsage(1))
    held = res(world, ticket.value)
    assert held.state is ResState.UNKNOWN
    month = Month.from_doc(world.docs()["month:2026-12"])
    assert month.alloc[Allocation.DEV].unknown == held.max_cost


async def test_a_genuine_late_reply_settles_and_a_sent_outcome_still_records() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        late = await gate.reserve(embed())
        assert await gate.mark_sent(late)
        await gate.unknown(late)
        await gate.settle(late, TokenUsage(1))  # same live invocation (L24)
        sent = await gate.reserve(embed())
        assert await gate.mark_sent(sent)
    await gate.settle(sent, TokenUsage(1))  # a SENT outcome is recorded whenever it comes
    assert (res(world, late.value).state, res(world, sent.value).state) == (
        ResState.SETTLED,
        ResState.SETTLED,
    )


async def test_unknown_settles_only_in_the_active_invocation_that_sent_it() -> None:
    world = await opened()
    mine = await running(world)
    theirs = await running(world, tenant=OTHER_TENANT)
    gate = world.gate()
    async with spend_scope(mine):
        held = await gate.reserve(chat())
        assert await gate.mark_sent(held)
        await gate.unknown(held)
        sent = await gate.reserve(chat())
        assert await gate.mark_sent(sent)
        async with spend_scope(theirs):  # another active run on the same gate
            with pytest.raises(Refused, match="not_live"):
                await gate.settle(held, TokenUsage(0, 0))
            await gate.settle(sent, TokenUsage(10, 0))  # a SENT outcome still records

        async def elsewhere() -> None:
            async with spend_scope(theirs):
                await gate.settle(held, TokenUsage(0, 0))

        with pytest.raises(Refused, match="not_live"):
            await asyncio.create_task(elsewhere())  # concurrently, from another task
        assert res(world, held.value).state is ResState.UNKNOWN
        await gate.settle(held, TokenUsage(10, 0))  # the sending invocation itself
    assert (res(world, held.value).state, res(world, sent.value).state) == (
        ResState.SETTLED,
        ResState.SETTLED,
    )
