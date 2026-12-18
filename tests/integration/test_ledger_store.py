"""The ledger store contract, on the in-memory store and on Azurite (same assertions)."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import pytest

from spa.app.ledger_store import (
    Health,
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerStore,
    LedgerUnavailableError,
    Replace,
    Snapshot,
    SnapshotStore,
    Touch,
)
from spa.testing.ledger_memory import MemoryLedgerStore, MemorySnapshotStore
from tests.integration.ledger_support import scratch_container, scratch_table


@asynccontextmanager
async def memory() -> AsyncIterator[LedgerStore]:
    yield MemoryLedgerStore()


@asynccontextmanager
async def memory_snapshots() -> AsyncIterator[SnapshotStore]:
    yield MemorySnapshotStore()


STORES: dict[str, Callable[[], AbstractAsyncContextManager[LedgerStore]]] = {
    "memory": memory,
    "azurite": scratch_table,
}
SNAPSHOTS: dict[str, Callable[[], AbstractAsyncContextManager[SnapshotStore]]] = {
    "memory": memory_snapshots,
    "azurite": scratch_container,
}


@pytest.fixture(params=list(STORES))
async def store(request: pytest.FixtureRequest) -> AsyncIterator[LedgerStore]:
    async with STORES[request.param]() as opened:
        yield opened


@pytest.fixture(params=list(SNAPSHOTS))
async def snapshots(request: pytest.FixtureRequest) -> AsyncIterator[SnapshotStore]:
    async with SNAPSHOTS[request.param]() as opened:
        yield opened


async def test_transaction_is_atomic(store: LedgerStore) -> None:
    await store.transact([Insert("a", {"n": 1})])
    stale = (await store.get(["a"]))["a"]
    await store.transact([Replace("a", {"n": 2}, stale.etag)])
    with pytest.raises(LedgerConflictError):
        await store.transact([Insert("b", {"n": 1}), Touch("a", stale.etag)])
    assert set(await store.get(["a", "b"])) == {"a"}


async def test_etag_conflict_and_touch(store: LedgerStore) -> None:
    await store.transact([Insert("a", {"n": 1})])
    first = (await store.get(["a"]))["a"]
    await store.transact([Touch("a", first.etag)])
    second = (await store.get(["a"]))["a"]
    assert second.etag != first.etag
    assert second.doc == {"n": 1}
    with pytest.raises(LedgerConflictError):
        await store.transact([Replace("a", {"n": 9}, first.etag)])


async def test_insert_exists(store: LedgerStore) -> None:
    await store.transact([Insert("a", {"n": 1})])
    with pytest.raises(LedgerExistsError):
        await store.transact([Insert("a", {"n": 2})])


async def test_replace_of_missing_row_conflicts(store: LedgerStore) -> None:
    await store.transact([Insert("a", {"n": 1})])
    etag = (await store.get(["a"]))["a"].etag
    with pytest.raises(LedgerConflictError):
        await store.transact([Replace("gone", {"n": 1}, etag)])


async def test_size_limit_refused(store: LedgerStore) -> None:
    with pytest.raises(LedgerUnavailableError):
        await store.transact([Insert(f"k{i:03d}", {"n": i}) for i in range(101)])


async def test_scan_is_paged_and_prefixed(store: LedgerStore) -> None:
    for start in range(0, 150, 50):
        await store.transact([Insert(f"res:{i:04d}", {"i": i}) for i in range(start, start + 50)])
    await store.transact([Insert("run:1", {"i": -1})])
    keys = [v.key async for v in store.scan("res:")]
    assert keys == [f"res:{i:04d}" for i in range(150)]


async def test_large_integers_stay_exact(store: LedgerStore) -> None:
    await store.transact([Insert("a", {"n": 2**53 + 1})])
    assert (await store.get(["a"]))["a"].doc["n"] == 2**53 + 1


async def test_blob_snapshot_and_health_adapter(snapshots: SnapshotStore) -> None:
    assert await snapshots.latest() is None
    assert await snapshots.health() is None
    first = Snapshot("20261218T120000Z-a", "2026-12-18T12:00:00+00:00", None, {"month:2026-12": {}})
    second = Snapshot("20261219T120000Z-b", "2026-12-19T12:00:00+00:00", first.id, {})
    await snapshots.append(first)
    await snapshots.append(second)
    assert await snapshots.latest_id() == second.id
    assert await snapshots.latest() == second
    with pytest.raises(ValueError, match="snapshot"):
        await snapshots.append(first)
    health = Health("OK", "2026-12-19T12:00:01+00:00", second.id, {"2026-12": 0})
    await snapshots.publish(health)
    await snapshots.publish(Health("UNCERTAIN", health.checked_at, second.id, {}))
    assert (await snapshots.health()) == Health("UNCERTAIN", health.checked_at, second.id, {})


async def test_three_clients_race_300_at_cap_with_full_readback(store: LedgerStore) -> None:
    from spa.app.ai import GateRefusedError
    from spa.app.spend import DirectScope, Ledger, LedgerGate, spend_scope
    from spa.app.spend_owner import OwnerOps, Snapshotter
    from spa.domain.ledger import Allocation, Month, Reservation
    from tests.unit.ledger.support import BUDGET, OWNER, Clock, budget, embed

    clock, snaps = Clock(), MemorySnapshotStore()
    allocations = {**BUDGET["allocations_usd"], "dev": "0.000150"}
    owner = OwnerOps(Ledger(store, snaps, clock=clock, caller=OWNER), owner=OWNER)
    await owner.open_month(budget(cap_total_usd="0.000150", allocations_usd=allocations))
    await Snapshotter(store, snaps, clock=clock).run()
    await owner.enable("2026-12")
    gates = [LedgerGate(Ledger(store, snaps, clock=clock, caller=c)) for c in ("w", "e", "o")]

    async def one(gate: LedgerGate) -> bool:
        try:
            async with spend_scope(DirectScope("query_embedding")):
                await gate.reserve(embed())
            return True
        except GateRefusedError:
            return False

    results = await asyncio.gather(*(one(gates[i % 3]) for i in range(300)))
    held = [Reservation.from_doc(v.doc) async for v in store.scan("res:")]
    month = Month.from_doc((await store.get(["month:2026-12"]))["month:2026-12"].doc)
    assert 0 < sum(results) == len(held) <= 150
    assert sum(r.max_cost for r in held) == month.alloc[Allocation.DEV].direct_open <= 150
