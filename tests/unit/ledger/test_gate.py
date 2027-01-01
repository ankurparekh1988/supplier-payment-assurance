"""Reserve, dispatch and outcomes through the real gate (L2-L11, L14-L17, L19, L23-L28, Q1)."""

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import pytest
from azure.core.credentials import AccessToken

from spa.adapters.metered import AzureAiConfig, azure_clients
from spa.app.ai import (
    Attempt,
    GateRefusedError,
    RefusalReason,
    TextRecords,
    Ticket,
    TokenUsage,
    Usage,
)
from spa.app.ledger_store import Health
from spa.app.spend import DirectScope, LedgerGate, Refused, RunScope, spend_scope
from spa.app.spend_runs import Runs
from spa.domain.ledger import Allocation, Month, Quota, Reservation, ResState
from tests.unit.ai import fixtures
from tests.unit.ai.support import FakeCredential
from tests.unit.ledger.support import (
    OTHER_TENANT,
    Lease,
    World,
    budget,
    chat,
    embed,
    opened,
    running,
    safety,
)

DIRECT = DirectScope("query_embedding")
CONFIG = AzureAiConfig(
    openai_endpoint="https://synthetic-aoai.openai.azure.com",
    safety_endpoint="https://synthetic-safety.cognitiveservices.azure.com",
    language_endpoint="https://synthetic-lang.cognitiveservices.azure.com",
    chat_deployment="chat",
    embedding_deployment="embed",
    openai_scope="https://ai.azure.com/.default",
    cognitive_scope="https://cognitiveservices.azure.com/.default",
)


def month(world: World) -> Month:
    return Month.from_doc(world.docs()["month:2026-12"])


def res(world: World, ticket_value: str) -> Reservation:
    return Reservation.from_doc(world.docs()[f"res:{ticket_value}"])


def quota(world: World, service: str) -> Quota:
    return Quota.from_doc(world.docs()[f"quota:{service}:2026-12"])


async def test_reserve_commits_month_run_quota_reservation_together() -> None:
    world = await opened()
    scope = await running(world)
    before = world.store.transactions
    async with spend_scope(scope):
        ticket = await world.gate().reserve(safety(3))
    assert world.store.transactions == before + 1
    assert quota(world, "language").reserved == 3
    assert month(world).day_f0["language"] == 3
    assert res(world, ticket.value).run_id == str(scope.run_id)


async def test_soft_cap_refuses_quota_exhausted() -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        with pytest.raises(GateRefusedError) as refused:
            await world.gate().reserve(safety(101))  # over the 100 a day
    assert refused.value.reason is RefusalReason.QUOTA_EXHAUSTED


async def test_pre_reservation_not_consumed_by_dev() -> None:
    world = await opened(
        file=budget(
            f0={
                "content_safety": {
                    "records_per_month": 1000,
                    "records_per_day": 1000,
                    "pre_reserved": {"eval": 900},
                }
            }
        )
    )
    from spa.app.ai import AiOperation

    async with spend_scope(DIRECT):
        await world.gate().reserve(safety(100, AiOperation.SHIELD))
        with pytest.raises(GateRefusedError) as refused:
            await world.gate().reserve(safety(1, AiOperation.SHIELD))
    assert refused.value.reason is RefusalReason.QUOTA_EXHAUSTED


async def test_lost_reserve_response_replay() -> None:
    world = await opened()
    world.store.fail_after_commit = True
    async with spend_scope(DIRECT):
        ticket = await world.gate().reserve(embed())
    assert [k for k in world.store.row_keys() if k.startswith("res:")] == [f"res:{ticket.value}"]
    assert month(world).alloc[Allocation.DEV].direct_open == res(world, ticket.value).max_cost


async def test_ledger_unreachable_never_calls_provider() -> None:
    world = await opened()
    world.store.unavailable = True

    def never(request: httpx.Request) -> httpx.Response:
        raise AssertionError("provider called")

    journal: list[tuple[Any, ...]] = []
    transport = httpx.MockTransport(never)
    gate = world.gate()
    async with (
        azure_clients(CONFIG, FakeCredential(journal), transport=transport) as ports_for,
        spend_scope(DIRECT),
    ):
        p = ports_for(gate)
        refused = await p.embedder.embed(["hello"])
    assert getattr(refused, "reason", None) is RefusalReason.SPEND_REFUSED
    assert journal == []


async def test_no_scope_refused() -> None:
    world = await opened()
    with pytest.raises(GateRefusedError):
        await world.gate().reserve(embed())


async def test_direct_chat_refused() -> None:
    world = await opened()
    with pytest.raises(Refused, match="direct_chat"):
        async with spend_scope(DIRECT):
            await world.ledger().reserve(chat())


async def test_unlisted_purpose_refused() -> None:
    world = await opened()
    with pytest.raises(Refused, match="purpose"):
        async with spend_scope(DirectScope("corpus_embedding")):
            await world.ledger().reserve(embed())


async def test_price_version_mismatch_refused() -> None:
    world = await opened()
    world.store.tamper("month:2026-12", price_version="v0")
    with pytest.raises(Refused, match="price_version"):
        async with spend_scope(DIRECT):
            await world.ledger().reserve(embed())


@pytest.mark.parametrize("change", ["kill_switch", "close", "takeover"])
async def test_dispatch_checks_month_run_reservation_atomically(change: str) -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        runs = Runs(world.ledger(), close_poll=0)
        if change == "kill_switch":
            await world.owner().disable()
        elif change == "close":
            await runs.close(
                scope.run_id,
                "FAILED",
                "test",
                outbox_id=scope.outbox_id,
                lease_gen=scope.lease_gen,
                wait=False,
            )
        else:
            await runs.take_over(
                scope.run_id, scope.tenant_id, scope.outbox_id, scope.lease_gen + 1
            )
        assert await gate.mark_sent(ticket) is False
    assert res(world, ticket.value).state is not ResState.SENT


async def test_dispatch_refuses_wrong_tenant_same_ids() -> None:
    world = await opened()
    scope = await running(world)
    async with spend_scope(scope):
        ticket = await world.gate().reserve(chat())
    forged = RunScope(
        OTHER_TENANT, scope.run_id, scope.outbox_id, scope.lease_gen, scope.generation, scope.renew
    )
    fingerprint = res(world, ticket.value).fingerprint
    assert await world.ledger().dispatch(ticket.value, forged, fingerprint, "h") is False
    with pytest.raises(Refused, match="run_tenant"):
        async with spend_scope(forged):
            await world.ledger().reserve(chat())


async def test_dispatch_refuses_wrong_outbox_or_lease_gen() -> None:
    world = await opened()
    scope = await running(world)
    async with spend_scope(scope):
        ticket = await world.gate().reserve(chat())
    fingerprint = res(world, ticket.value).fingerprint
    for forged in (
        RunScope(
            scope.tenant_id,
            scope.run_id,
            scope.run_id,
            scope.lease_gen,
            scope.generation,
            scope.renew,
        ),
        RunScope(
            scope.tenant_id,
            scope.run_id,
            scope.outbox_id,
            scope.lease_gen + 1,
            scope.generation,
            scope.renew,
        ),
    ):
        assert await world.ledger().dispatch(ticket.value, forged, fingerprint, "h") is False


async def test_inherited_scope_after_exit_refused() -> None:
    world = await opened()
    release = asyncio.Event()
    gate = world.gate()

    async def straggler() -> None:
        await release.wait()
        await gate.reserve(embed())

    async with spend_scope(DIRECT):
        task = asyncio.create_task(straggler())
        await asyncio.sleep(0)
    release.set()
    with pytest.raises(GateRefusedError):
        await task


async def test_lease_lost_during_token_acquisition_never_dispatches() -> None:
    world = await opened()
    lease = Lease()
    scope = await running(world, lease=lease)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())
        lease.lost = True  # lost while the token was being requested
        assert await gate.mark_sent(ticket) is False
    assert res(world, ticket.value).state is ResState.RESERVED
    assert lease.renewals == 1


async def test_sent_flag_set_before_true() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket) is True
        assert await gate.mark_sent(ticket) is False


async def test_lost_sent_response_token_decides() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        world.store.fail_after_commit = True
        assert await gate.mark_sent(ticket) is True
    assert res(world, ticket.value).state is ResState.SENT
    assert await world.ledger().dispatch(ticket.value, DIRECT, "x", "foreign") is False


async def test_restarted_process_never_sends() -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        ticket = await world.gate().reserve(embed())
        restarted = world.gate()  # no nonce, no live state
        assert await restarted.mark_sent(ticket) is False


async def test_only_token_hash_persisted() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
    doc = world.docs()[f"res:{ticket.value}"]
    assert len(doc["dispatch_token_hash"]) == 64
    assert "nonce" not in str(doc)


async def test_no_dispatch_after_90s_but_settle_accepted() -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        late = await gate.reserve(chat())
        sent = await gate.reserve(chat())
        assert await gate.mark_sent(sent)
        world.clock.advance(seconds=91)
        assert await gate.mark_sent(late) is False
        await gate.settle(sent, TokenUsage(10, 5))
    assert res(world, sent.value).state is ResState.SETTLED


async def test_blackout_and_cross_month_unknown() -> None:
    world = await opened()
    gate = world.gate()
    world.clock.now = datetime(2026, 12, 31, 23, 45, tzinfo=UTC)
    await world.snapshotter().run()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        assert await gate.mark_sent(ticket)
        world.clock.now = datetime(2026, 12, 31, 23, 55, tzinfo=UTC)
        with pytest.raises(GateRefusedError):
            await gate.reserve(embed())  # the last ten minutes
        world.clock.now = datetime(2027, 1, 1, 0, 1, tzinfo=UTC)
        await gate.unknown(ticket)
        with pytest.raises(Refused, match="no_month"):
            await world.ledger().reserve(embed())  # no January row: no calls
    assert res(world, ticket.value).month == "2026-12"
    assert month(world).alloc[Allocation.DEV].unknown == res(world, ticket.value).max_cost


async def test_timeout_cancel_reset_after_sent_held_unknown() -> None:
    world = await opened()
    gate = world.gate()

    def reset(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("reset")

    async with (
        azure_clients(
            CONFIG, FakeCredential([]), transport=httpx.MockTransport(reset)
        ) as ports_for,
        spend_scope(DIRECT),
    ):
        p = ports_for(gate)
        await p.embedder.embed(["hello"])
    (held,) = [Reservation.from_doc(d) for k, d in world.docs().items() if k.startswith("res:")]
    assert held.state is ResState.UNKNOWN
    assert month(world).alloc[Allocation.DEV].unknown == held.max_cost


async def test_settle_idempotent() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(5))
        settled = month(world).alloc[Allocation.DEV].settled
        await gate.settle(ticket, TokenUsage(5))
    assert month(world).alloc[Allocation.DEV].settled == settled
    assert month(world).alloc[Allocation.DEV].direct_open == 0


async def test_overrun_prompt_tokens_disables() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())  # counted 5
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(6))
    assert (month(world).enabled, month(world).disabled_reason) == (False, "overrun")


async def test_actual_above_cap_recorded_in_full() -> None:
    allocations = {"dev": "0.000002", "eval": "0", "eval_partial": "0", "di_s0": "0"}
    world = await opened(file=budget(cap_total_usd="0.000002", allocations_usd=allocations))
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
        await gate.settle(ticket, TokenUsage(1_000_000))
    after = month(world)
    assert after.alloc[Allocation.DEV].settled == 158_000
    assert not after.enabled


async def test_late_genuine_response_only_settles_unknown() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
        await gate.unknown(ticket)
        with pytest.raises(Refused, match="not_live"):
            await world.gate().settle(ticket, TokenUsage(5))  # another process
        await gate.settle(ticket, TokenUsage(5))  # the same live invocation
    assert res(world, ticket.value).state is ResState.SETTLED
    assert month(world).alloc[Allocation.DEV].unknown == 0


async def test_f0_records_reserved_to_used_and_released() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        sent = await gate.reserve(safety(4))
        await gate.mark_sent(sent)
        await gate.settle(sent, TextRecords(4))
        await gate.reserve(safety(2))
    assert (quota(world, "language").reserved, quota(world, "language").used) == (2, 4)
    world.clock.advance(seconds=41)
    await Runs(world.ledger()).reconcile()
    assert (quota(world, "language").reserved, month(world).day_f0["language"]) == (0, 4)


async def test_unknown_then_settled_no_double_f0_debit() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(safety(3))
        await gate.mark_sent(ticket)
        await gate.unknown(ticket)
        await gate.settle(ticket, TextRecords(3))
    assert (quota(world, "language").reserved, quota(world, "language").used) == (0, 3)


async def test_release_after_day_rollover_returns_nothing() -> None:
    world = await opened()
    async with spend_scope(DIRECT):
        await world.gate().reserve(safety(5))
    world.clock.advance(hours=13)  # the next UTC day
    await world.snapshotter().run()
    async with spend_scope(DIRECT):
        await world.gate().reserve(safety(1))  # rolls the day over
    await Runs(world.ledger()).reconcile()
    assert month(world).day_f0["language"] == 1


async def test_record_operation_for_polling() -> None:
    world = await opened()
    gate = world.gate()
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await gate.mark_sent(ticket)
        await gate.record_operation(ticket, "https://op/123")
    assert await world.ledger().operation_location(ticket.value) == "https://op/123"


@pytest.mark.parametrize(
    ("header", "stored"), [("req-1", "req-1"), ("bad id!", None), (None, None)]
)
async def test_request_id_persisted_on_matching_reservation(
    header: str | None, stored: str | None
) -> None:
    world = await opened()

    def answer(request: httpx.Request) -> httpx.Response:
        headers = {"apim-request-id": header} if header else {}
        return httpx.Response(
            200, headers=headers, content=fixtures.body(fixtures.embedding_body(1))
        )

    async with (
        azure_clients(
            CONFIG, FakeCredential([]), transport=httpx.MockTransport(answer)
        ) as ports_for,
        spend_scope(DIRECT),
    ):
        p = ports_for(world.gate())
        await p.embedder.embed(["hello"])
    (settled,) = [Reservation.from_doc(d) for k, d in world.docs().items() if k.startswith("res:")]
    assert (settled.state, settled.request_id) == (ResState.SETTLED, stored)


@dataclass
class Journaled:
    """The real ledger gate, journaling each call into the transport's shared journal."""

    gate: LedgerGate
    journal: list[tuple[Any, ...]]

    async def reserve(self, attempt: Attempt) -> Ticket:
        self.journal.append(("reserve",))
        return await self.gate.reserve(attempt)

    async def mark_sent(self, ticket: Ticket) -> bool:
        confirmed = await self.gate.mark_sent(ticket)
        self.journal.append(("mark_sent", confirmed))
        return confirmed

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        self.journal.append(("settle",))
        await self.gate.settle(ticket, usage, request_id=request_id)

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        self.journal.append(("unknown",))
        await self.gate.unknown(ticket, request_id=request_id)


@dataclass
class StopDuringToken(FakeCredential):
    """A credential during whose token request the owner pulls the kill switch."""

    world: World | None = None

    async def get_token(self, *scopes: str, **kwargs: Any) -> AccessToken:
        assert self.world is not None
        await self.world.owner().disable()
        return await super().get_token(*scopes, **kwargs)


@pytest.mark.parametrize(
    ("case", "steps", "state"),
    [
        ("success", ["reserve", "token", "mark_sent", "request", "settle"], ResState.SETTLED),
        ("no_scope", ["reserve"], None),
        ("stopped_during_token", ["reserve", "token", "mark_sent"], ResState.RESERVED),
        (
            "failure_after_sent",
            ["reserve", "token", "mark_sent", "request", "unknown"],
            ResState.UNKNOWN,
        ),
    ],
)
async def test_spa22_order_and_denials_with_the_real_gate(
    case: str, steps: list[str], state: ResState | None
) -> None:
    world = await opened()
    journal: list[tuple[Any, ...]] = []

    def answer(request: httpx.Request) -> httpx.Response:
        journal.append(("request",))
        status = 500 if case == "failure_after_sent" else 200
        return httpx.Response(status, content=fixtures.body(fixtures.embedding_body(1)))

    credential = (
        StopDuringToken(journal, world=world)
        if case == "stopped_during_token"
        else FakeCredential(journal)
    )
    gate = Journaled(world.gate(), journal)
    async with azure_clients(
        CONFIG, credential, transport=httpx.MockTransport(answer)
    ) as ports_for:
        p = ports_for(gate)
        if case == "no_scope":
            refused = await p.embedder.embed(["hello"])
        else:
            async with spend_scope(DIRECT):
                refused = await p.embedder.embed(["hello"])
    assert [step[0] for step in journal] == steps
    held = [Reservation.from_doc(d) for k, d in world.docs().items() if k.startswith("res:")]
    assert [r.state for r in held] == ([state] if state else [])
    if case in ("no_scope", "stopped_during_token"):
        assert getattr(refused, "reason", None) is RefusalReason.SPEND_REFUSED
    if case == "stopped_during_token":
        assert ("mark_sent", False) in journal


@pytest.mark.parametrize(
    "health",
    [
        Health("UNCERTAIN", "2026-12-18T12:00:00+00:00", None, {"2026-12": 0}),
        Health("MISMATCH", "2026-12-18T12:00:00+00:00", None, {"2026-12": 0}),
        Health("OK", "2026-12-16T11:00:00+00:00", "x", {"2026-12": 0}),
        Health("OK", "2026-12-18T12:00:00+00:00", "x", {"2026-12": 1}),
        Health("OK", "2026-12-18T12:00:00+00:00", "x", {"2027-01": 0}),
        Health("OK", "2026-12-18T12:00:00+00:00", "not-the-latest", {"2026-12": 0}),
    ],
    ids=["uncertain", "mismatch", "stale", "generation", "month", "snapshot"],
)
async def test_running_gate_refuses_bad_health(health: Health) -> None:
    world = await opened()
    gate = world.gate()
    latest = await world.snaps.latest_id()
    if health.snapshot_id == "x":
        health = Health(health.status, health.checked_at, latest, health.generations)
    async with spend_scope(DIRECT):
        ticket = await gate.reserve(embed())
        await world.snaps.publish(health)  # published while the worker runs
        assert await gate.mark_sent(ticket) is False
        with pytest.raises(GateRefusedError):
            await gate.reserve(embed())


async def test_300_attempts_race_for_the_last_unit() -> None:
    allocations = {"dev": "0.000150", "eval": "0", "eval_partial": "0", "di_s0": "0"}
    world = await opened(file=budget(cap_total_usd="0.000150", allocations_usd=allocations))
    ledgers = [world.ledger(caller) for caller in ("worker", "eval", "owner")]
    async with spend_scope(DIRECT):
        prefill = await ledgers[0].reserve(embed(["x" * 940]))  # 149 of the 150
    assert res(world, prefill).max_cost == 149

    async def one(i: int) -> str:
        try:
            async with spend_scope(DIRECT):
                return "won:" + await ledgers[i % 3].reserve(embed())
        except Refused as refusal:
            return refusal.reason

    results = await asyncio.gather(*(one(i) for i in range(300)))
    won = [r.removeprefix("won:") for r in results if r.startswith("won:")]
    refused = Counter(r for r in results if not r.startswith("won:"))
    assert len(won) == 1 and sum(refused.values()) == 299
    assert set(refused) <= {"allocation", "contention"} and refused["allocation"] > 0
    held = {k.removeprefix("res:") for k in world.docs() if k.startswith("res:")}
    assert held == {prefill, *won}
    assert month(world).alloc[Allocation.DEV].direct_open == 150
    with pytest.raises(Refused, match="allocation"):  # exhausted, not contended
        async with spend_scope(DIRECT):
            await ledgers[1].reserve(embed())


@pytest.mark.parametrize("row", ["month", "run"])
async def test_dispatch_is_conditional_on_month_and_run_versions(row: str) -> None:
    world = await opened()
    scope = await running(world)
    gate = world.gate()
    async with spend_scope(scope):
        ticket = await gate.reserve(chat())

        def interleave(ops: Any) -> None:
            if row == "month":
                world.store.tamper("month:2026-12", enabled=False)
            else:
                world.store.tamper(f"devrun:{scope.run_id}", state="CLOSING")

        world.store.before_transact = interleave
        assert await gate.mark_sent(ticket) is False
    assert res(world, ticket.value).state is ResState.RESERVED
