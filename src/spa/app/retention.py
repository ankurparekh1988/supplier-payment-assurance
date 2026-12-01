"""Retention: prune finished outbox work, one tenant at a time, as the worker.

A row is pruned 45 days after it became terminal (not after it was created), and only
once no poison obligation for it remains. Obligations go 30 days after publication.
Unpublished obligations are never pruned. Runs as its own entry point under the worker
identity; the dispatcher never holds the worker's credentials.
"""

import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from spa.app.lifecycle import Gate, Job

logger = logging.getLogger(__name__)

BATCH = 100
"""Rows per tenant per run; the next daily run takes the rest."""


@dataclass(frozen=True, slots=True)
class Pruned:
    """What was removed in one tenant.

    Attributes:
        obligations (int): Published obligations removed.
        rows (int): Outbox rows (with their ``processed_event``) removed.
    """

    obligations: int
    rows: int


class PruneTransaction(Protocol):
    """Worker-identity operations for retention."""

    async def tenants(self) -> list[UUID]:
        """Every tenant id."""

    async def prune_tenant(self, tenant_id: UUID, batch: int) -> Pruned:
        """Prune one tenant's eligible rows, obligations first."""


class PruneStore(Protocol):
    """Opens worker transactions for retention."""

    def transaction(self) -> AbstractAsyncContextManager[PruneTransaction]:
        """A short, deadline-bounded transaction; commits on success."""


class Pruner:
    """The retention job."""

    def __init__(self, store: PruneStore, gate: Gate) -> None:
        """Wire the ports.

        Args:
            store (PruneStore): The worker's database identity.
            gate (Gate): The startup gate; pruning never runs at startup.
        """
        self._store = store
        self._gate = gate

    async def run(self) -> Pruned:
        """Prune every tenant, each in its own transaction.

        Returns:
            Pruned: Totals across tenants.
        """
        await self._gate.check(Job.PRUNE)
        async with self._store.transaction() as tx:
            tenants = await tx.tenants()
        obligations = rows = 0
        for tenant_id in tenants:
            async with self._store.transaction() as tx:
                pruned = await tx.prune_tenant(tenant_id, BATCH)
            obligations += pruned.obligations
            rows += pruned.rows
        logger.info("outbox.pruned obligations=%d rows=%d", obligations, rows)
        return Pruned(obligations, rows)
