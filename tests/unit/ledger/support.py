"""A ledger world for tests: memory stores, a controllable clock, owner and snapshot roles."""

import json
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID

from spa.app.ai import AiOperation, Attempt
from spa.app.prices import PRICE_VERSION
from spa.app.spend import Ledger, LedgerGate, RunScope
from spa.app.spend_owner import BudgetFile, OwnerOps, Snapshotter, parse_budget
from spa.testing.ledger_memory import MemoryLedgerStore, MemorySnapshotStore

OWNER = "owner-oid"
WORKER = "worker-oid"
NOW = datetime(2026, 12, 18, 12, 0, tzinfo=UTC)
TENANT, OTHER_TENANT = UUID(int=1), UUID(int=2)
INVESTIGATION = UUID(int=10)
OUTBOX, OUTBOX_2 = UUID(int=100), UUID(int=200)

BUDGET: dict[str, Any] = {
    "month": "2026-12",
    "price_version": PRICE_VERSION,
    "cap_total_usd": "10.00",
    "allocations_usd": {"dev": "10.00", "eval": "0", "eval_partial": "0", "di_s0": "0"},
    "direct_purposes_usd": {"query_embedding": "0.05"},
    "agent_runs_per_day": 60,
    "f0": {
        "language": {"records_per_month": 1000, "records_per_day": 100, "pre_reserved": {}},
        "content_safety": {
            "records_per_month": 1000,
            "records_per_day": 100,
            "pre_reserved": {"eval": 200},
        },
    },
}


@dataclass
class Clock:
    """A settable UTC clock."""

    now: datetime = NOW

    def __call__(self) -> datetime:
        return self.now

    def advance(self, **delta: float) -> None:
        self.now += timedelta(**delta)


def budget(blob: str = "blob-0", **changes: Any) -> BudgetFile:
    return parse_budget({**BUDGET, **changes}, blob=blob)


def topup(n: int, predecessor: str, dev: str = "3.00", **changes: Any) -> BudgetFile:
    data: dict[str, Any] = {
        "month": "2026-12",
        "topup": n,
        "predecessor": predecessor,
        "cap_total_usd": dev,
        "allocations_usd": {"dev": dev},
    }
    return parse_budget({**data, **changes}, blob=f"blob-{n}")


def embed(texts: list[str] | None = None) -> Attempt:
    body = json.dumps({"input": texts or ["hello"], "dimensions": 1024}).encode()
    return Attempt(AiOperation.EMBEDDINGS, body)


def chat(content: str = "hi", cap: int = 100) -> Attempt:
    payload = {"messages": [{"role": "user", "content": content}], "max_completion_tokens": cap}
    return Attempt(AiOperation.CHAT, json.dumps(payload).encode())


def safety(records: int = 1, operation: AiOperation = AiOperation.PII) -> Attempt:
    return Attempt(operation, b"{}", text_records=records)


@dataclass
class World:
    """Everything a ledger test needs, sharing one store."""

    store: MemoryLedgerStore = field(default_factory=MemoryLedgerStore)
    snaps: MemorySnapshotStore = field(default_factory=MemorySnapshotStore)
    clock: Clock = field(default_factory=Clock)

    def ledger(self, caller: str = WORKER) -> Ledger:
        return Ledger(self.store, self.snaps, clock=self.clock, caller=caller)

    def gate(self, caller: str = WORKER) -> LedgerGate:
        return LedgerGate(self.ledger(caller))

    def owner(self, caller: str = OWNER) -> OwnerOps:
        return OwnerOps(self.ledger(caller), owner=OWNER)

    def snapshotter(self) -> Snapshotter:
        return Snapshotter(self.store, self.snaps, clock=self.clock)

    def docs(self) -> Mapping[str, Mapping[str, Any]]:
        from spa.testing.ledger_memory import entity_docs

        return entity_docs(self.store)


async def opened(*, enable: bool = True, file: BudgetFile | None = None) -> World:
    """A world with December opened, snapshotted healthy and (by default) enabled."""
    world = World()
    await world.owner().open_month(file or budget())
    assert (await world.snapshotter().run()).status == "OK"
    if enable:
        await world.owner().enable("2026-12")
    return world


@dataclass
class Lease:
    """A fake fenced lease: ``renew`` raises once lost."""

    lost: bool = False
    renewals: int = 0

    async def renew(self) -> None:
        self.renewals += 1
        if self.lost:
            raise RuntimeError("lease lost")


async def running(
    world: World,
    *,
    tenant: UUID = TENANT,
    outbox: UUID = OUTBOX,
    lease_gen: int = 1,
    lease: Lease | None = None,
    run_no: int = 1,
) -> RunScope:
    """Claim and start a run; return its spend scope."""
    from spa.app.spend_runs import Claimed, Runs

    runs = Runs(world.ledger())
    claimed = await runs.claim(tenant, INVESTIGATION, run_no, 0, OUTBOX_2, 1)
    assert isinstance(claimed, Claimed)
    await runs.take_over(claimed.run_id, tenant, outbox, lease_gen)
    held = lease or Lease()
    return RunScope(tenant, claimed.run_id, outbox, lease_gen, claimed.generation, held.renew)
