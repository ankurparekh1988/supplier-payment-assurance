"""Publication: the dispatcher's sweep and poison publication, and the API fast path.

No database lock is held across a queue call. Candidates are read in a short
transaction that ends before any send; after a send, a compare-and-set marker records
it only if the row is still the same generation and snapshot. A failed or unknown send
writes nothing, and duplicate physical sends are harmless because the worker
deduplicates. ``publish_count`` and ``last_published_at`` therefore count
dispatcher-confirmed publications only, not every physical send.
"""

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Literal, Protocol
from uuid import UUID

from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.app.queue import POISON_TTL, WORK_TTL, MessageQueue, QueueUnavailableError
from spa.domain.envelope import Envelope, seal

logger = logging.getLogger(__name__)

PAGE = 50
"""Candidates read per page."""
PAGES = 10
"""Pages per run, so one run is bounded."""
SEND_BUDGET = timedelta(seconds=5)
"""Application deadline for one queue send."""


@dataclass(frozen=True, slots=True)
class Candidate:
    """A row eligible for (re)publication, with the snapshot the marker compares.

    Attributes:
        envelope (Envelope): What to send.
        publish_count (int): Confirmed publications so far.
        last_published_at (datetime | None): The last confirmed publication.
        due_at (datetime): ``coalesce(last_published_at, created_at)``: the sweep order.
    """

    envelope: Envelope
    publish_count: int
    last_published_at: datetime | None
    due_at: datetime


@dataclass(frozen=True, slots=True)
class Obligation:
    """An unpublished poison obligation for one replay generation.

    Attributes:
        envelope (Envelope): The row's immutable fields with the obligation's
            generation, not the row's current one.
    """

    envelope: Envelope


@dataclass(frozen=True, slots=True)
class Alerts:
    """Counts the dispatcher reports as alerts.

    Attributes:
        republished (int): Nonterminal rows confirmed published more than 3 times.
        overdue (int): Nonterminal rows older than 45 minutes.
    """

    republished: int
    overdue: int


class DispatchTransaction(Protocol):
    """Metadata-only operations on the ``spa_dispatcher`` identity."""

    async def candidates(self, after: tuple[datetime, UUID] | None, limit: int) -> list[Candidate]:
        """Rows due for publication, oldest first, after the keyset cursor."""

    async def mark_published(self, candidate: Candidate) -> bool:
        """Record a confirmed publication if the row still matches the snapshot."""

    async def obligations(self, limit: int) -> list[Obligation]:
        """Unpublished poison obligations, oldest first."""

    async def mark_poisoned(self, obligation: Obligation) -> bool:
        """Mark the obligation published; DEAD → POISONED if still that generation."""

    async def alerts(self) -> Alerts:
        """Counts for the alert log lines."""


class DispatchStore(Protocol):
    """Opens dispatcher transactions."""

    def transaction(self) -> AbstractAsyncContextManager[DispatchTransaction]:
        """A short, deadline-bounded transaction; commits on success."""


@dataclass(slots=True)
class Report:
    """What one dispatcher run did.

    Attributes:
        published (int): Sends confirmed by the marker.
        stale (int): Sent, but the row had moved on; nothing recorded.
        failed (int): Sends that failed or timed out; nothing recorded.
        poisoned (int): Poison obligations published.
    """

    published: int = 0
    stale: int = 0
    failed: int = 0
    poisoned: int = 0


async def _send(queue: MessageQueue, body: str, ttl: timedelta) -> bool:
    try:
        async with asyncio.timeout(SEND_BUDGET.total_seconds()):
            await queue.send(body, ttl)
    except (QueueUnavailableError, TimeoutError):
        return False
    return True


class Dispatcher:
    """The scheduled publication job (metadata only, across tenants)."""

    def __init__(
        self,
        store: DispatchStore,
        work: MessageQueue,
        poison: MessageQueue,
        key: bytes,
        gate: Gate,
    ) -> None:
        """Wire the ports.

        Args:
            store (DispatchStore): The dispatcher's database identity.
            work (MessageQueue): The work queue.
            poison (MessageQueue): The poison queue.
            key (bytes): The envelope key.
            gate (Gate): The startup gate.
        """
        self._store = store
        self._work = work
        self._poison = poison
        self._key = key
        self._gate = gate

    async def run(self, sweep_job: Job = Job.PUBLISH_SWEEP) -> Report:
        """One scheduled run: sweep, then poison publication, then alerts.

        Args:
            sweep_job (Job): ``PUBLISH_SWEEP`` normally, ``MAINTENANCE_REPUBLISH`` at
                startup; the gate decides what each may do.

        Returns:
            Report: Counts for the run.
        """
        report = Report()
        try:
            await self._gate.check(sweep_job)
            await self.sweep(report)
        except WindowClosedError as exc:
            logger.info("outbox.closed: %s", exc)
        except Exception as exc:
            logger.warning("outbox.alert kind=sweep_failed error=%s", type(exc).__name__)
        try:
            await self._gate.check(Job.POISON_PUBLISH)
            await self.publish_poison(report)
        except WindowClosedError as exc:
            logger.info("outbox.closed: %s", exc)
        except Exception as exc:
            logger.warning("outbox.alert kind=poison_failed error=%s", type(exc).__name__)
        await self._alert()
        logger.info(
            "outbox.dispatch published=%d stale=%d failed=%d poisoned=%d",
            report.published,
            report.stale,
            report.failed,
            report.poisoned,
        )
        return report

    async def sweep(self, report: Report) -> None:
        """Publish due rows in bounded keyset pages; one failure never blocks the rest.

        Args:
            report (Report): Updated in place.
        """
        cursor: tuple[datetime, UUID] | None = None
        for _ in range(PAGES):
            async with self._store.transaction() as tx:
                page = await tx.candidates(cursor, PAGE)
            for candidate in page:
                if not await _send(self._work, seal(candidate.envelope, self._key), WORK_TTL):
                    report.failed += 1
                    continue
                async with self._store.transaction() as tx:
                    marked = await tx.mark_published(candidate)
                if marked:
                    report.published += 1
                else:
                    report.stale += 1
            if len(page) < PAGE:
                return
            last = page[-1]
            cursor = (last.due_at, last.envelope.outbox_id)

    async def publish_poison(self, report: Report) -> None:
        """Publish unpublished poison obligations, each for its own generation.

        Args:
            report (Report): Updated in place.
        """
        async with self._store.transaction() as tx:
            pending = await tx.obligations(PAGE)
        for obligation in pending:
            if not await _send(self._poison, seal(obligation.envelope, self._key), POISON_TTL):
                report.failed += 1
                continue
            async with self._store.transaction() as tx:
                if await tx.mark_poisoned(obligation):
                    report.poisoned += 1

    async def _alert(self) -> None:
        try:
            async with self._store.transaction() as tx:
                alerts = await tx.alerts()
        except Exception as exc:
            logger.warning("outbox.alert kind=alert_query_failed error=%s", type(exc).__name__)
            return
        if alerts.republished:
            logger.warning("outbox.alert kind=publish_count_high rows=%d", alerts.republished)
        if alerts.overdue:
            logger.warning("outbox.alert kind=nonterminal_overdue rows=%d", alerts.overdue)


FastPathResult = Literal["sent", "failed", "disabled"]


class FastPath:
    """Best-effort publication straight after a commit, from the API.

    Sends only; never writes status, so a send that fails or never confirms leaves the
    row for the sweep. Call it only after the transaction that wrote the row committed.
    """

    def __init__(self, work: MessageQueue, key: bytes) -> None:
        """Keep the queue and key.

        Args:
            work (MessageQueue): The work queue (send-only use).
            key (bytes): The envelope key.
        """
        self._work = work
        self._key = key

    async def publish(self, envelope: Envelope) -> FastPathResult:
        """Send one committed row's wake-up.

        Args:
            envelope (Envelope): From the committed row.

        Returns:
            FastPathResult: ``sent`` or ``failed`` (which includes unknown outcomes).
        """
        try:
            sent = await _send(self._work, seal(envelope, self._key), WORK_TTL)
        except Exception:
            # The row is committed; whatever went wrong here, the sweep publishes it.
            sent = False
        result: FastPathResult = "sent" if sent else "failed"
        logger.info("outbox.fast_path result=%s outbox=%s", result, envelope.outbox_id)
        return result
