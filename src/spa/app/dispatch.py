"""Publication: the dispatcher's sweep and poison publication, and the API fast path.

No database lock is held across a queue call. Candidates are read in a short
transaction. Immediately before each send, a one-statement claim checks that the row
(or obligation) is still eligible and unchanged since it was read, and records the
attempt time. After a send, a compare-and-set marker records the publication only if
the row is still the same generation and snapshot. A failed or unknown send records
nothing but the attempt, and duplicate physical sends are harmless because the worker
deduplicates. ``publish_count`` and ``last_published_at`` therefore count
dispatcher-confirmed publications only, not every physical send.

The attempt time is what keeps every run making progress: an attempted row is due
again only after the retry interval, behind rows not yet tried, so rows that keep
failing can't hold the head of the queue across runs. Several failed sends in a row
are read as a queue outage: the run stops sending and reports failure.
"""

import asyncio
import logging
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, field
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
OUTAGE_AFTER = 3
"""Consecutive failed sends after which a run stops sending: the queue is down."""


@dataclass(frozen=True, slots=True)
class Candidate:
    """A row eligible for (re)publication, with the snapshot the claim and marker compare.

    Attributes:
        envelope (Envelope): What to send.
        publish_count (int): Confirmed publications so far.
        last_published_at (datetime | None): The last confirmed publication.
        attempted_at (datetime | None): The last send attempt, whatever its outcome.
        due_at (datetime): When it became due: the sweep order.
    """

    envelope: Envelope
    publish_count: int
    last_published_at: datetime | None
    attempted_at: datetime | None
    due_at: datetime


@dataclass(frozen=True, slots=True)
class Obligation:
    """An unpublished poison obligation for one replay generation.

    Attributes:
        envelope (Envelope): The row's immutable fields with the obligation's
            generation, not the row's current one.
        attempted_at (datetime | None): The last send attempt, whatever its outcome.
        due_at (datetime): When it became due: the publication order.
    """

    envelope: Envelope
    attempted_at: datetime | None
    due_at: datetime


ObligationCursor = tuple[datetime, UUID, int]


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

    async def claim(self, candidate: Candidate) -> bool:
        """Record an attempt if the row is still eligible and unchanged; else False."""

    async def mark_published(self, candidate: Candidate) -> bool:
        """Record a confirmed publication if the row still matches the snapshot."""

    async def obligations(self, after: ObligationCursor | None, limit: int) -> list[Obligation]:
        """Unpublished obligations due for an attempt, oldest first, after the cursor."""

    async def claim_obligation(self, obligation: Obligation) -> bool:
        """Record an attempt if the obligation is still unpublished and unchanged."""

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
        skipped (int): No longer eligible (or changed) at the claim; not sent.
        stale (int): Sent, but the row had moved on; nothing recorded.
        failed (int): Sends that failed or whose outcome is unknown; only the attempt
            is recorded.
        poisoned (int): Poison obligations published.
        problems (list[str]): Why the run as a whole failed, if it did.
    """

    published: int = 0
    skipped: int = 0
    stale: int = 0
    failed: int = 0
    poisoned: int = 0
    problems: list[str] = field(default_factory=list)
    _failed_in_a_row: int = 0

    @property
    def ok(self) -> bool:
        """Whether the run completed; individual rows that failed don't count.

        Returns:
            bool: False after a sweep or poison error, or a queue outage.
        """
        return not self.problems

    @property
    def outage(self) -> bool:
        """Whether sending has stopped for this run.

        Returns:
            bool: True once the queue looks down.
        """
        return "queue_unavailable" in self.problems

    def sent(self, ok: bool) -> None:
        """Count one send's result and detect an outage.

        Args:
            ok (bool): Whether the send succeeded.
        """
        if ok:
            self._failed_in_a_row = 0
            return
        self.failed += 1
        self._failed_in_a_row += 1
        if self._failed_in_a_row >= OUTAGE_AFTER and not self.outage:
            self.problems.append("queue_unavailable")


async def _send(queue: MessageQueue, body: str, ttl: timedelta) -> bool:
    try:
        async with asyncio.timeout(SEND_BUDGET.total_seconds()) as deadline:
            await queue.send(body, ttl)
    except (QueueUnavailableError, TimeoutError):
        return False
    # A send that returned only after its deadline is unknown, not sent.
    return not deadline.expired()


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

        A job the window refuses is skipped, not failed. The alert counts are read
        whatever the window: they change nothing.

        Args:
            sweep_job (Job): ``PUBLISH_SWEEP`` normally, ``MAINTENANCE_REPUBLISH`` at
                startup; the gate decides what each may do.

        Returns:
            Report: Counts for the run; ``ok`` is False if it failed as a whole.
        """
        report = Report()
        try:
            await self._gate.check(sweep_job)
            await self.sweep(report)
        except WindowClosedError as exc:
            logger.info("outbox.closed: %s", exc)
        except Exception as exc:
            report.problems.append("sweep_failed")
            logger.warning("outbox.alert kind=sweep_failed error=%s", type(exc).__name__)
        try:
            await self._gate.check(Job.POISON_PUBLISH)
            await self.publish_poison(report)
        except WindowClosedError as exc:
            logger.info("outbox.closed: %s", exc)
        except Exception as exc:
            report.problems.append("poison_failed")
            logger.warning("outbox.alert kind=poison_failed error=%s", type(exc).__name__)
        if report.outage:
            logger.warning("outbox.alert kind=queue_unavailable failed=%d", report.failed)
        await self._alert()
        logger.info(
            "outbox.dispatch published=%d skipped=%d stale=%d failed=%d poisoned=%d ok=%s",
            report.published,
            report.skipped,
            report.stale,
            report.failed,
            report.poisoned,
            report.ok,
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
                if report.outage:
                    return
                async with self._store.transaction() as tx:
                    claimed = await tx.claim(candidate)
                if not claimed:
                    report.skipped += 1
                    continue
                sent = await _send(self._work, seal(candidate.envelope, self._key), WORK_TTL)
                report.sent(sent)
                if not sent:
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
        cursor: ObligationCursor | None = None
        for _ in range(PAGES):
            async with self._store.transaction() as tx:
                page = await tx.obligations(cursor, PAGE)
            for obligation in page:
                if report.outage:
                    return
                async with self._store.transaction() as tx:
                    claimed = await tx.claim_obligation(obligation)
                if not claimed:
                    report.skipped += 1
                    continue
                sent = await _send(self._poison, seal(obligation.envelope, self._key), POISON_TTL)
                report.sent(sent)
                if not sent:
                    continue
                async with self._store.transaction() as tx:
                    if await tx.mark_poisoned(obligation):
                        report.poisoned += 1
            if len(page) < PAGE:
                return
            last = page[-1]
            cursor = (last.due_at, last.envelope.outbox_id, last.envelope.replay_count)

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

    Sends only; never writes status or the attempt time, so a send that fails or never
    confirms leaves the row for the sweep. Call it only after the transaction that wrote
    the row committed.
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
