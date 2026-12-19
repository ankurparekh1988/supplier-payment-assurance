"""Ports for the spend ledger's table and its snapshot container (contract 11).

Every entity lives in one partition, so one call to :meth:`LedgerStore.transact` is one
atomic entity-group transaction: every operation applies, or none does.
"""

from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final, Protocol

MAX_OPS: Final = 100
"""An entity-group transaction holds at most this many operations."""


class LedgerUnavailableError(Exception):
    """The store couldn't be reached or answered uncertainly; never carries SDK text."""


class LedgerConflictError(Exception):
    """An ``If-Match`` condition failed (HTTP 412): someone changed the row."""


class LedgerExistsError(Exception):
    """An insert found the row already present."""


class SnapshotExistsError(ValueError):
    """A snapshot id is already taken: appends never replace and never fork."""


class HealthConflictError(Exception):
    """Health changed since it was read: a newer result stands, this one isn't published."""


@dataclass(frozen=True)
class Versioned:
    """One entity as read, with the ETag a later conditional write must match.

    Attributes:
        key (str): The row key.
        doc (Mapping[str, Any]): The entity's document.
        etag (str): Its version.
    """

    key: str
    doc: Mapping[str, Any]
    etag: str


@dataclass(frozen=True)
class Insert:
    """Create ``key``; fails the whole transaction if it exists."""

    key: str
    doc: Mapping[str, Any]


@dataclass(frozen=True)
class Replace:
    """Replace ``key`` only if it still has ``etag``."""

    key: str
    doc: Mapping[str, Any]
    etag: str


@dataclass(frozen=True)
class Touch:
    """Change nothing, but fail the transaction unless ``key`` still has ``etag``.

    Used to make a dispatch conditional on the month and run rows it validated.
    """

    key: str
    etag: str


Op = Insert | Replace | Touch


class LedgerStore(Protocol):
    """The ledger table."""

    async def get(self, keys: Sequence[str]) -> dict[str, Versioned]:
        """Read the keys that exist; absent keys are simply missing from the result."""
        ...

    def scan(self, prefix: str) -> AsyncIterator[Versioned]:
        """Every entity whose key starts with ``prefix``, in key order, paged."""
        ...

    async def transact(self, ops: Sequence[Op]) -> None:
        """Apply every operation atomically, or raise and apply none."""
        ...


@dataclass(frozen=True)
class Snapshot:
    """An append-only copy of every ledger entity, chained to its predecessor.

    Attributes:
        id (str): Its position in the chain, zero-padded so ids sort; created only if
            absent, so two competing appends can't both extend the same predecessor.
        taken_at (str): ISO time.
        predecessor (str | None): The previous snapshot's id; None only for the first.
        entities (Mapping[str, Mapping[str, Any]]): Documents by key.
    """

    id: str
    taken_at: str
    predecessor: str | None
    entities: Mapping[str, Mapping[str, Any]]


@dataclass(frozen=True)
class Health:
    """The snapshot workflow's verdict, read at every admission and dispatch.

    Attributes:
        status (str): ``OK``, ``UNCERTAIN`` or ``MISMATCH``.
        checked_at (str): ISO time of the comparison.
        snapshot_id (str | None): The latest good snapshot.
        generations (Mapping[str, int]): Month generation seen, by month key.
        tip (str | None): The furthest chain position ever accepted. Carried through
            every non-OK publication, so a lost latest snapshot is never forgotten.
        cleared (str | None): The failure hold this comparison started after: a later
            hold means a failure since that couldn't be published.
    """

    status: str
    checked_at: str
    snapshot_id: str | None
    generations: Mapping[str, int]
    tip: str | None = None
    cleared: str | None = None


class SnapshotStore(Protocol):
    """The snapshot container: written only by the snapshot identity."""

    async def latest(self) -> Snapshot | None:
        """The most recent snapshot, or None if there has never been one."""
        ...

    async def latest_id(self) -> str | None:
        """The most recent snapshot's id, without reading its body."""
        ...

    async def ids(self) -> list[str]:
        """Every snapshot id in the container, in order."""
        ...

    async def get(self, snapshot_id: str) -> Snapshot | None:
        """One snapshot by id, or None if it isn't there."""
        ...

    async def health(self) -> Health | None:
        """The current health result, or None."""
        ...

    async def health_version(self) -> tuple[Health | None, str | None]:
        """The health result and its version (None for both when there is none yet)."""
        ...

    async def publish_if(self, health: Health, version: str | None) -> None:
        """Replace health only if it is still at ``version``; None creates it only if absent.

        Raises:
            HealthConflictError: If health changed (or appeared) since that read.
        """
        ...

    async def held(self) -> str | None:
        """The latest failure hold's token, or None if there has never been one."""
        ...

    async def hold(self) -> None:
        """Record a failure that couldn't be published, leaving health untouched.

        Writes a fresh token: admission is refused until a health result that started
        after it (``Health.cleared``) is published.
        """
        ...

    async def append(self, snapshot: Snapshot) -> None:
        """Add a snapshot; never replaces one.

        Raises:
            SnapshotExistsError: If that id exists (a competing append won).
        """
        ...

    async def publish(self, health: Health) -> None:
        """Tests only: replace the health result unconditionally."""
        ...
