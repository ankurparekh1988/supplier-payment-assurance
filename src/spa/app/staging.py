"""Raw staging retention: staged rows go within 168 hours, verified or not.

A manifest's rows are deleted once normalization has verified them, or once their
deadline (``staged_at`` + 168 h, database time) has passed, whichever is first. The
deadline is never extended, and an expired, unverified version is never re-staged
automatically. Rows are deleted in bounded batches; the manifest is marked
``RAW_DELETED``, with its disposition and one audit row, only in the transaction that
finds none left. The manifest itself stays as provenance.

Access ends at the deadline exactly: the only read path refuses from then on. Deletion
follows on the next prune run, bounded per run; a manifest past its deadline that still
holds rows is reported as overdue. A manifest that fails (a lock held elsewhere, say) is
skipped and retried on the next run, and the run reports the failure; it never stops
the other manifests. Deletion here is live, logical deletion. Copies in backups or
checkpoints follow their own horizons; nothing here claims physical erasure.
"""

import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Protocol
from uuid import UUID

from spa.app.lifecycle import Gate, Job

logger = logging.getLogger(__name__)

BATCH = 5_000
"""Rows deleted per transaction."""
MAX_TRANSACTIONS = 200
"""Deletion transactions per run; anything left waits for the next run and is reported."""


class Disposition(StrEnum):
    """Why a manifest's staged rows were deleted."""

    VERIFIED_DELETED = "VERIFIED_DELETED"
    EXPIRED_UNVERIFIED = "EXPIRED_UNVERIFIED"


class StagingUnavailableError(Exception):
    """The manifest's staged rows can't be read: expired, deleted or not staged."""


@dataclass(frozen=True, slots=True)
class Step:
    """One deletion transaction's result.

    Attributes:
        deleted (int): Rows deleted in it.
        disposition (Disposition | None): Set when the manifest was completed.
    """

    deleted: int
    disposition: Disposition | None


@dataclass(frozen=True, slots=True)
class StagingPruned:
    """What one run removed.

    Attributes:
        rows (int): Staged rows deleted.
        verified (int): Manifests completed as verified deletions.
        expired (int): Manifests completed as expired, unverified deletions.
        overdue (int): Manifests past their deadline still holding rows afterwards.
        failed (int): Manifests (or tenants) skipped after an error; retried next run.
    """

    rows: int
    verified: int
    expired: int
    overdue: int
    failed: int = 0

    @property
    def ok(self) -> bool:
        """Whether nothing failed and nothing is left past its deadline.

        Returns:
            bool: True when the run fully kept the retention rule.
        """
        return self.failed == 0 and self.overdue == 0


class StagingTransaction(Protocol):
    """Worker-identity operations for staging retention."""

    async def tenants(self) -> list[UUID]:
        """Every tenant id."""

    async def due(self, tenant_id: UUID, limit: int) -> list[UUID]:
        """Manifests whose rows are due for deletion, earliest deadline first."""

    async def delete_batch(self, tenant_id: UUID, manifest_id: UUID, batch: int) -> Step:
        """Lock the manifest, recheck it, delete a batch, and complete it if none remain."""

    async def overdue(self) -> int:
        """Manifests past their deadline that still hold rows, across tenants."""


class StagingStore(Protocol):
    """Opens worker transactions for staging retention."""

    def transaction(self) -> AbstractAsyncContextManager[StagingTransaction]:
        """A short, deadline-bounded transaction; commits on success."""


class StagingPruner:
    """The staging retention step of the prune job."""

    def __init__(self, store: StagingStore, gate: Gate) -> None:
        """Wire the ports.

        Args:
            store (StagingStore): The worker's database identity.
            gate (Gate): The window gate; never runs at startup or while restoring.
        """
        self._store = store
        self._gate = gate

    async def run(self) -> StagingPruned:
        """Delete due staged rows in every tenant, within the per-run bound.

        Returns:
            StagingPruned: Totals, how many manifests are still overdue, and how many
                were skipped after an error.
        """
        await self._gate.check(Job.PRUNE)
        return await self.sweep()

    async def sweep(self) -> StagingPruned:
        """Delete due staged rows without asking the gate.

        Only for the restore obligations, run by the window start before any access is
        enabled (the gate refuses pruning while restoring). Everything else calls
        :meth:`run`.

        Returns:
            StagingPruned: As :meth:`run`.
        """
        async with self._store.transaction() as tx:
            tenants = await tx.tenants()
        rows = verified = expired = failed = 0
        budget = MAX_TRANSACTIONS
        for tenant_id in tenants:
            try:
                async with self._store.transaction() as tx:
                    manifests = await tx.due(tenant_id, MAX_TRANSACTIONS)
            except Exception as exc:
                failed += 1
                _skipped("tenant", tenant_id, exc)
                continue
            for manifest_id in manifests:
                while budget > 0:
                    budget -= 1
                    try:
                        async with self._store.transaction() as tx:
                            step = await tx.delete_batch(tenant_id, manifest_id, BATCH)
                    except Exception as exc:
                        # Rolled back; earlier batches stay committed. Retried next run.
                        failed += 1
                        _skipped("manifest", manifest_id, exc)
                        break
                    rows += step.deleted
                    if step.disposition is Disposition.VERIFIED_DELETED:
                        verified += 1
                    if step.disposition is Disposition.EXPIRED_UNVERIFIED:
                        expired += 1
                    if step.disposition is not None or step.deleted == 0:
                        break
        async with self._store.transaction() as tx:
            overdue = await tx.overdue()
        result = StagingPruned(rows, verified, expired, overdue, failed)
        logger.info(
            "ingest.staging_pruned rows=%d verified=%d expired=%d failed=%d",
            rows,
            verified,
            expired,
            failed,
        )
        if overdue:
            # The operator's signal: staging past its deadline still exists (FR-17).
            logger.warning("ingest.staging_overdue manifests=%d", overdue)
        return result


def _skipped(kind: str, object_id: UUID, exc: Exception) -> None:
    # The class name only: database messages can carry values.
    logger.warning(
        "ingest.staging_prune_failed %s=%s error=%s", kind, object_id, type(exc).__name__
    )
