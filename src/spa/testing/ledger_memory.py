"""In-memory ledger table and snapshot container with the real stores' semantics.

Used by unit tests, and by the contract suite beside Azurite. A transaction is atomic,
ETags change on every write (a :class:`Touch` included), and more than 100 operations
are refused. While :data:`DB_TRANSACTION_OPEN` is set, any call raises, proving no
ledger call ever runs inside a database transaction.
"""

import asyncio
import copy
import json
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextvars import ContextVar
from typing import Any, Final
from uuid import uuid4

from spa.app.ledger_store import (
    MAX_OPS,
    Health,
    HealthConflictError,
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerUnavailableError,
    Op,
    Snapshot,
    SnapshotExistsError,
    Touch,
    Versioned,
)

DB_TRANSACTION_OPEN: Final[ContextVar[bool]] = ContextVar("DB_TRANSACTION_OPEN", default=False)
"""Set by tests around a database transaction; any ledger call then fails."""


class RemoteCallInTransactionError(AssertionError):
    """A ledger call was made while a database transaction was open."""


def _guard() -> None:
    if DB_TRANSACTION_OPEN.get():
        raise RemoteCallInTransactionError("ledger call inside a database transaction")


class MemoryLedgerStore:
    """A dict of entities, versioned by a counter."""

    def __init__(self) -> None:
        """Start empty and reachable."""
        self._rows: dict[str, tuple[dict[str, Any], str]] = {}
        self._version = 0
        self._lock = asyncio.Lock()
        self.unavailable = False
        self.fail_after_commit = False
        self.transactions = 0
        self.before_transact: Callable[[Sequence[Op]], None] | None = None
        """Tests only: runs just before a transaction's checks, to interleave a change."""

    def _etag(self) -> str:
        self._version += 1
        return f"v{self._version}"

    async def get(self, keys: Sequence[str]) -> dict[str, Versioned]:
        """Read the keys that exist."""
        _guard()
        if self.unavailable:
            raise LedgerUnavailableError
        await asyncio.sleep(0)
        return {
            k: Versioned(k, copy.deepcopy(self._rows[k][0]), self._rows[k][1])
            for k in keys
            if k in self._rows
        }

    async def scan(self, prefix: str) -> AsyncIterator[Versioned]:
        """Every entity under ``prefix`` in key order, one at a time (paged)."""
        _guard()
        if self.unavailable:
            raise LedgerUnavailableError
        for key in sorted(k for k in self._rows if k.startswith(prefix)):
            await asyncio.sleep(0)
            if key in self._rows:
                doc, etag = self._rows[key]
                yield Versioned(key, copy.deepcopy(doc), etag)

    async def transact(self, ops: Sequence[Op]) -> None:
        """Apply all or nothing."""
        _guard()
        if self.unavailable:
            raise LedgerUnavailableError
        if not 0 < len(ops) <= MAX_OPS or len({op.key for op in ops}) != len(ops):
            raise LedgerUnavailableError
        await asyncio.sleep(0)
        if self.before_transact is not None:
            hook, self.before_transact = self.before_transact, None
            hook(ops)
        async with self._lock:
            for op in ops:
                current = self._rows.get(op.key)
                if isinstance(op, Insert):
                    if current is not None:
                        raise LedgerExistsError
                elif current is None or current[1] != op.etag:
                    raise LedgerConflictError
            for op in ops:
                if isinstance(op, Touch):
                    self._rows[op.key] = (self._rows[op.key][0], self._etag())
                else:
                    # A JSON round trip, as the table stores it: no shared references.
                    self._rows[op.key] = (json.loads(json.dumps(op.doc)), self._etag())
            self.transactions += 1
        if self.fail_after_commit:
            self.fail_after_commit = False
            raise LedgerUnavailableError

    def delete(self, key: str) -> None:
        """Tests only: lose a row, as a bug or a mistaken command could."""
        del self._rows[key]

    def tamper(self, key: str, **changes: Any) -> None:
        """Tests only: edit a row without a legal transition."""
        doc, _ = self._rows[key]
        doc.update(changes)
        self._rows[key] = (doc, self._etag())

    def row_keys(self) -> list[str]:
        """Tests only: every key."""
        return sorted(self._rows)


class MemorySnapshotStore:
    """Snapshots in a list and one health result."""

    def __init__(self) -> None:
        """Start with no history."""
        self.snapshots: list[Snapshot] = []
        self.current_health: Health | None = None
        self.unavailable = False
        self.list_unavailable = False
        """Tests only: listing fails while reading and publishing still work."""
        self.health_read_failures = 0
        """Tests only: this many health reads fail transiently."""
        self.publish_failures = 0
        """Tests only: this many conditional publications fail transiently."""
        self.hold_token: str | None = None
        self._health_version = 0

    async def latest(self) -> Snapshot | None:
        """The snapshot with the greatest id."""
        latest = await self.latest_id()
        return await self.get(latest) if latest is not None else None

    async def latest_id(self) -> str | None:
        """The greatest snapshot id."""
        ids = await self.ids()
        return ids[-1] if ids else None

    async def ids(self) -> list[str]:
        """Every snapshot id, in order."""
        _guard()
        if self.unavailable or self.list_unavailable:
            raise LedgerUnavailableError
        return sorted(s.id for s in self.snapshots)

    async def get(self, snapshot_id: str) -> Snapshot | None:
        """One snapshot by id."""
        _guard()
        if self.unavailable:
            raise LedgerUnavailableError
        return next((s for s in self.snapshots if s.id == snapshot_id), None)

    async def health(self) -> Health | None:
        """The published health result."""
        return (await self.health_version())[0]

    async def health_version(self) -> tuple[Health | None, str | None]:
        """The health result and its version."""
        _guard()
        if self.unavailable or self.health_read_failures > 0:
            self.health_read_failures = max(0, self.health_read_failures - 1)
            raise LedgerUnavailableError
        if self.current_health is None:
            return None, None
        return self.current_health, f"h{self._health_version}"

    async def publish_if(self, health: Health, version: str | None) -> None:
        """Replace health only if still at ``version`` (None: only if absent)."""
        _guard()
        if self.publish_failures > 0:
            self.publish_failures -= 1
            raise LedgerUnavailableError
        current = None if self.current_health is None else f"h{self._health_version}"
        if current != version:
            raise HealthConflictError("health changed since it was read")
        await self.publish(health)

    async def held(self) -> str | None:
        """The latest failure hold's token."""
        _guard()
        if self.unavailable:
            raise LedgerUnavailableError
        return self.hold_token

    async def hold(self) -> None:
        """Record a failure that couldn't be published."""
        _guard()
        if self.unavailable:
            raise LedgerUnavailableError
        self.hold_token = uuid4().hex

    async def append(self, snapshot: Snapshot) -> None:
        """Create the snapshot only if its id is free, as the blob store does."""
        if any(s.id == snapshot.id for s in self.snapshots):
            raise SnapshotExistsError("snapshot already exists")
        self.snapshots.append(snapshot)

    async def publish(self, health: Health) -> None:
        """Tests only: replace the health result unconditionally."""
        self.current_health = health
        self._health_version += 1


def entity_docs(store: MemoryLedgerStore) -> Mapping[str, Mapping[str, Any]]:
    """Tests only: every entity's document."""
    return {k: copy.deepcopy(v[0]) for k, v in store._rows.items()}
