"""The ledger store contract, on the in-memory store and on Azurite (same assertions)."""

import asyncio
from collections import Counter
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager

import pytest

from spa.app.ledger_store import (
    Health,
    HealthConflictError,
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerStore,
    LedgerUnavailableError,
    Replace,
    Snapshot,
    SnapshotExistsError,
    SnapshotStore,
    Touch,
)
from spa.app.spend import DirectScope, Ledger, LedgerGate, Refused, spend_scope
from spa.app.spend_owner import OwnerOps, Snapshotter
from spa.app.spend_runs import Runs
from spa.domain.ledger import Allocation, Month, Reservation, ResState
from spa.testing.ledger_memory import MemoryLedgerStore, MemorySnapshotStore
from tests.integration.ledger_support import scratch_backing, scratch_container, scratch_table
from tests.unit.ledger.support import BUDGET, OWNER, Clock, budget, embed

DIRECT = DirectScope("query_embedding")
Clients = Callable[[], AbstractAsyncContextManager[LedgerStore]]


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


@asynccontextmanager
async def memory_backing() -> AsyncIterator[Clients]:
    shared = MemoryLedgerStore()

    @asynccontextmanager
    async def client() -> AsyncIterator[LedgerStore]:
        yield shared  # one process's memory: its "clients" share the same rows

    yield client


BACKINGS: dict[str, Callable[[], AbstractAsyncContextManager[Clients]]] = {
    "memory": memory_backing,
    "azurite": scratch_backing,
}


@pytest.fixture(params=list(BACKINGS))
async def backing(request: pytest.FixtureRequest) -> AsyncIterator[Clients]:
    async with BACKINGS[request.param]() as opened:
        yield opened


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
    first = Snapshot("0000000000", "2026-12-18T12:00:00+00:00", None, {"month:2026-12": {}})
    second = Snapshot("0000000001", "2026-12-19T12:00:00+00:00", first.id, {})
    await snapshots.append(first)
    await snapshots.append(second)
    assert await snapshots.ids() == [first.id, second.id]
    assert await snapshots.latest_id() == second.id
    assert await snapshots.latest() == second
    assert await snapshots.get(first.id) == first
    assert await snapshots.get("0000000009") is None
    with pytest.raises(SnapshotExistsError):  # a competing append never replaces or forks
        await snapshots.append(Snapshot(second.id, "2026-12-19T12:00:02+00:00", first.id, {}))
    health = Health("OK", "2026-12-19T12:00:01+00:00", second.id, {"2026-12": 0})
    assert await snapshots.health_version() == (None, None)
    await snapshots.publish_if(health, None)  # created only if absent
    with pytest.raises(HealthConflictError):
        await snapshots.publish_if(health, None)
    read, version = await snapshots.health_version()
    assert read == health and version is not None
    stop = Health("MISMATCH", "2026-12-19T12:00:02+00:00", None, {}, second.id)
    await snapshots.publish_if(stop, version)  # bound to the version read
    with pytest.raises(HealthConflictError):  # a stale publisher can't overwrite it
        await snapshots.publish_if(health, version)
    assert await snapshots.health() == stop
    assert await snapshots.held() is None
    await snapshots.hold()  # an unpublished failure, beside health
    first_hold = await snapshots.held()
    await snapshots.hold()
    assert first_hold is not None and await snapshots.held() not in (None, first_hold)
    assert await snapshots.health() == stop  # health itself is never touched
    await snapshots.publish(health)
    await snapshots.publish(Health("UNCERTAIN", health.checked_at, second.id, {}))
    assert (await snapshots.health()) == Health("UNCERTAIN", health.checked_at, second.id, {})


async def _open_month(store: LedgerStore, snaps: SnapshotStore, clock: Clock, cap: str) -> None:
    owner = OwnerOps(Ledger(store, snaps, clock=clock, caller=OWNER), owner=OWNER)
    allocations = {**BUDGET["allocations_usd"], "dev": cap}
    await owner.open_month(budget(cap_total_usd=cap, allocations_usd=allocations))
    assert (await Snapshotter(store, snaps, clock=clock).run()).status == "OK"
    await owner.enable("2026-12")


async def test_three_clients_race_300_for_the_last_unit_with_full_readback(
    backing: Clients,
) -> None:
    clock, snaps = Clock(), MemorySnapshotStore()
    async with AsyncExitStack() as stack:
        stores = [await stack.enter_async_context(backing()) for _ in range(3)]
        await _open_month(stores[0], snaps, clock, "0.000150")
        ledgers = [
            Ledger(s, snaps, clock=clock, caller=c) for s, c in zip(stores, "weo", strict=True)
        ]
        async with spend_scope(DIRECT):
            prefill = await ledgers[0].reserve(embed(["x" * 940]))  # 149 of the 150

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
        held = [Reservation.from_doc(v.doc) async for v in stores[2].scan("res:")]
        assert {r.id for r in held} == {prefill, *won}
        found = (await stores[1].get(["month:2026-12"]))["month:2026-12"]
        dev = Month.from_doc(found.doc).alloc[Allocation.DEV]
        assert dev.direct_open == sum(r.max_cost for r in held) == 150
        with pytest.raises(Refused, match="allocation"):  # exhausted, not contended
            async with spend_scope(DIRECT):
                await ledgers[1].reserve(embed())


async def test_a_new_client_reconciles_what_a_dead_process_left(backing: Clients) -> None:
    clock, snaps = Clock(), MemorySnapshotStore()
    async with backing() as first:
        await _open_month(first, snaps, clock, "10.00")
        gate = LedgerGate(Ledger(first, snaps, clock=clock, caller="worker-a"))
        async with spend_scope(DIRECT):
            ticket = await gate.reserve(embed())
            assert await gate.mark_sent(ticket)
    clock.advance(minutes=5)  # the first process is gone; only persisted data remains
    async with backing() as second:
        counts = await Runs(Ledger(second, snaps, clock=clock, caller="worker-b")).reconcile()
        found = await second.get([f"res:{ticket.value}", "month:2026-12"])
        held = Reservation.from_doc(found[f"res:{ticket.value}"].doc)
        dev = Month.from_doc(found["month:2026-12"].doc).alloc[Allocation.DEV]
    assert (counts["unknown"], held.state) == (1, ResState.UNKNOWN)
    assert (dev.unknown, dev.direct_open) == (held.max_cost, 0)
