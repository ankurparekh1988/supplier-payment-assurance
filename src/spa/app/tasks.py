"""Queue worker use cases: validate, load, lease, authorize, run and finish one task.

The outbox row is the truth and the message only a wake-up. A task runs under a
fenced lease (owner + generation); every write checks the fence, so a worker that lost
its lease can't renew, commit or record a failure over a newer owner. The final
transaction takes its locks in one order: the actor's membership, then the handler's
business rows, then the outbox row (the fence). Only then does the handler write, and
the effect, ``processed_event`` and ``DONE`` commit together. The message is deleted
only after that commit. No database transaction is held across a handler's
preparation or any queue call.

Only an intentional handler failure counts towards DEAD: a handler raises
:class:`HandlerFailedError` for it, and it counts only once the transaction has rolled
back. Every other error, wherever it is raised (a lock or statement timeout, a lost
connection, a lease renewal that failed, an unknown commit outcome), is retried without
counting and without touching the message: the next delivery re-reads the row.

Effects inside the platform happen at most once per dedup key. Calls to outside
systems can't be made exactly-once here: :class:`Lease` narrows the window and carries
the generation an idempotency key or ledger reservation needs (contract 13).
"""

import asyncio
import contextlib
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Final, Literal, Protocol, TypeVar
from uuid import UUID

from spa.app.authz import MATRIX, Permission, Role
from spa.app.lifecycle import Gate, Job, WindowClosedError
from spa.app.queue import MessageQueue, QueueMessage, QueueUnavailableError, ReceiptLostError
from spa.domain.envelope import Envelope, EnvelopeRejectedError, fingerprint, open_envelope

logger = logging.getLogger(__name__)

MAX_FAILURES = 5
"""Recorded handler failures before a task goes DEAD (delivery counts never count)."""
DEFER_MARGIN = timedelta(seconds=30)
CUTOFF_HIDE: Final = timedelta(seconds=300)
"""How long a task this execution may not take stays hidden: past its whole execution."""
"""Added to a live lease's remaining time when a duplicate delivery is deferred."""
DELIVERY_ALERT = 10
"""Deliveries without a recorded failure before an alert."""

Outcome = Literal[
    "rejected",
    "missing",
    "mismatch",
    "stale",
    "duplicate",
    "deferred",
    "closed",
    "retry",
    "done",
    "refused",
    "failed",
    "dead",
    "lease_lost",
]


@dataclass(frozen=True, slots=True)
class Timings:
    """Lease and visibility timings; tests shorten the heartbeat, never the rules.

    Attributes:
        lease_ttl (timedelta): How long a lease lasts without renewal.
        visibility (timedelta): How long a received message stays hidden.
        heartbeat (timedelta): How often the lease and visibility are renewed.
        failure_backoff (timedelta): Hide a failed task's message this long per failure.
    """

    lease_ttl: timedelta = timedelta(minutes=5)
    visibility: timedelta = timedelta(minutes=5)
    heartbeat: timedelta = timedelta(seconds=150)
    failure_backoff: timedelta = timedelta(seconds=30)


@dataclass(frozen=True, slots=True)
class HumanActor:
    """A person a task acts for: object id within a directory. Never a session.

    Attributes:
        oid (UUID): Object id.
        tid (UUID): Directory id.
    """

    oid: UUID = field(repr=False)
    tid: UUID = field(repr=False)


@dataclass(frozen=True, slots=True)
class ServiceActor:
    """A platform job a task acts for.

    Attributes:
        name (str): The service name stored on the row.
    """

    name: str


TaskActor = HumanActor | ServiceActor


@dataclass(frozen=True, slots=True)
class Task:
    """An outbox row's trusted fields, as loaded from the database.

    Attributes:
        envelope (Envelope): The immutable identity of the work and its generation.
        subject_id (UUID | None): The business object it concerns.
        actor (TaskActor): Who it acts for.
    """

    envelope: Envelope
    subject_id: UUID | None
    actor: TaskActor = field(repr=False)


@dataclass(frozen=True, slots=True)
class LoadedRow:
    """A row and its current state, read under the envelope's tenant.

    Attributes:
        task (Task): The trusted fields.
        status (str): Outbox status.
        failure_count (int): Recorded failures.
        processed (bool): Whether ``processed_event`` exists for it.
        lease_remaining (timedelta | None): Time left on a live lease, None if none.
    """

    task: Task
    status: str
    failure_count: int
    processed: bool
    lease_remaining: timedelta | None


@dataclass(frozen=True, slots=True)
class Grant:
    """A lease this worker holds.

    Attributes:
        owner (str): Unique per acquisition.
        gen (int): The fencing generation.
    """

    owner: str
    gen: int


TERMINAL = frozenset({"DONE", "DEAD", "POISONED"})


class EffectScope(Protocol):
    """The final transaction, as handed to a handler's ``apply`` and refusal hook.

    Feature stores accept it and run their writes on its connection.
    """


class WorkerTransaction(EffectScope, Protocol):
    """Outbox operations in one worker transaction. Implemented in ``spa.db``."""

    async def load(self, tenant_id: UUID, outbox_id: UUID) -> LoadedRow | None:
        """Select the tenant (service context) and read the row, or None."""

    async def acquire(self, task: Task, owner: str, ttl: timedelta) -> int | None:
        """Take the lease if the row is eligible; the new generation, or None."""

    async def renew(self, task: Task, grant: Grant, ttl: timedelta) -> bool:
        """Extend the lease if this worker still holds it."""

    async def lock_actor(self, task: Task) -> frozenset[str]:
        """Lock a human actor's live memberships in the task's tenant; their roles."""

    async def use_service_context(self, tenant_id: UUID) -> None:
        """Select the tenant for service work."""

    async def fence(self, task: Task, grant: Grant) -> bool:
        """Lock the row (``FOR UPDATE``) if this worker still holds a live lease."""

    async def finish(self, task: Task, refusal: str | None) -> None:
        """After a fence: record ``processed_event`` and mark DONE."""

    async def record_failure(self, task: Task, grant: Grant) -> int | None:
        """Count a failure under the fence; at the limit, DEAD plus a poison obligation.

        Returns:
            int | None: The new failure count, or None if the fence failed.
        """

    async def complete_dead(self, task: Task) -> bool:
        """Finish a DEAD transition a crash interrupted (count at the limit)."""

    async def audit(
        self,
        task: Task,
        action: str,
        outcome: str,
        reason: str | None,
        before: str | None = None,
        after: str | None = None,
    ) -> None:
        """Append a SYSTEM audit row about this task in its tenant."""


class WorkerStore(Protocol):
    """Opens worker transactions on the ``spa_worker`` identity."""

    def transaction(self) -> AbstractAsyncContextManager[WorkerTransaction]:
        """A short, deadline-bounded transaction; commits on success."""


Prepare = Callable[[Task, "Lease"], Awaitable[object]]
LockRows = Callable[[Task, EffectScope], Awaitable[None]]
Apply = Callable[[Task, object, EffectScope], Awaitable[object]]
OnRefused = Callable[[Task, str, EffectScope], Awaitable[None]]
OnTerminal = Callable[[Task, EffectScope], Awaitable[None]]
AfterCommit = Callable[[Task, object], Awaitable[None]]


@dataclass(frozen=True, slots=True)
class Handler:
    """What runs for one event type, and who may cause it to run.

    Attributes:
        event_type (str): The event type it handles.
        permission (Permission | None): What a human actor must hold; None means
            only services may cause it.
        services (frozenset[str]): Services that may cause it.
        prepare (Prepare): Work outside any transaction; may make guarded external
            calls through the lease. Returns what ``apply`` needs.
        apply (Apply): The business writes, inside the final transaction, after the
            fence has proved this worker still owns the task. What it returns is handed
            to ``after_commit``.
        on_refused (OnRefused | None): The feature's safe terminal writes when the
            actor is revoked or unauthorized; also only after the fence.
        lock_rows (LockRows | None): Locks (and may read) the business rows that
            ``apply``, ``on_refused`` or ``on_terminal`` will write, before the outbox
            row is locked. It must not write or call anything outside the database.
        on_terminal (OnTerminal | None): Database-only writes when the task actually
            becomes DEAD (failure limit, an interrupted DEAD completed, or an admin
            failure), in the same transaction; never on a failure below the limit.
        after_commit (AfterCommit | None): Best-effort work after the final transaction
            committed, given what ``apply`` returned (e.g. publishing the next task).
            A failure is logged and never changes the outcome; the sweep is the backstop.

    A callback reports a deterministic failure by raising :class:`HandlerFailedError`;
    any other exception it lets escape is retried without counting.
    """

    event_type: str
    permission: Permission | None
    services: frozenset[str]
    prepare: Prepare
    apply: Apply
    on_refused: OnRefused | None = None
    lock_rows: LockRows | None = None
    on_terminal: OnTerminal | None = None
    after_commit: AfterCommit | None = None


class LeaseLostError(Exception):
    """This worker no longer holds the lease; it must stop and write nothing."""


class HandlerFailedError(Exception):
    """A handler's deliberate verdict that this task can't succeed as it stands.

    Raise it from ``prepare``, ``lock_rows`` or ``apply`` for a deterministic failure
    (invalid business data, a definite refusal from the outside service). It is the only
    error that counts towards DEAD. Anything else a handler lets escape is treated as
    transient and retried, so a handler must not use it for timeouts or lost connections.
    """


T = TypeVar("T")


class StepRefusedError(Exception):
    """The actor's authority was refused at a fenced step; nothing was written."""

    def __init__(self, refusal: str) -> None:
        """Keep the refusal code.

        Args:
            refusal (str): ``actor_revoked`` or ``unauthorized``.
        """
        super().__init__(refusal)
        self.refusal = refusal


class Lease:
    """A held lease: renew it, and fence external calls with it (contract 13).

    The fence can't be atomic with a remote call: a process paused after renewing can
    still send late. So ``external_send`` allows one attempt in flight per lease and
    yields the generation, which the outside call's idempotency key or ledger
    reservation must carry.
    """

    def __init__(
        self,
        store: WorkerStore,
        task: Task,
        grant: Grant,
        ttl: timedelta,
        handler: Handler | None = None,
    ) -> None:
        """Keep what renewal and fenced steps need.

        Args:
            store (WorkerStore): Opens renewal and step transactions.
            task (Task): The leased task.
            grant (Grant): Owner and generation.
            ttl (timedelta): Lease length.
            handler (Handler | None): The task's handler, whose authorization and locks a
                fenced step takes; None where no step runs.
        """
        self._store = store
        self._task = task
        self._grant = grant
        self._ttl = ttl
        self._handler = handler
        self._lost = False
        self._sending = False

    @property
    def gen(self) -> int:
        """The fencing generation.

        Returns:
            int: ``lease_gen`` as acquired.
        """
        return self._grant.gen

    @property
    def lost(self) -> bool:
        """Whether a renewal has failed.

        Returns:
            bool: True once the lease is known lost.
        """
        return self._lost

    async def renew(self) -> None:
        """Extend the lease.

        Raises:
            LeaseLostError: If it was lost, now or earlier.
        """
        if self._lost:
            raise LeaseLostError("lease lost")
        async with self._store.transaction() as tx:
            renewed = await tx.renew(self._task, self._grant, self._ttl)
        if not renewed:
            self._lost = True
            raise LeaseLostError("lease lost")

    async def fenced_step(self, step: Callable[[EffectScope], Awaitable[T]]) -> T:
        """Run one database step in its own transaction, under the final transaction's checks.

        The order is the consumer's: the actor's authorization, the handler's row locks,
        then the fence, then the step. It never finishes the task and makes no outside
        call: the step gets only the transaction.

        Args:
            step (Callable[[EffectScope], Awaitable[T]]): The writes, given the transaction.

        Returns:
            T: What the step returned, once committed.

        Raises:
            LeaseLostError: If the lease is lost, now or earlier.
            StepRefusedError: If the actor's authority is refused.
            RuntimeError: If the lease has no handler.
        """
        if self._lost:
            raise LeaseLostError("lease lost")
        if self._handler is None:
            raise RuntimeError("a fenced step needs the task's handler")
        async with self._store.transaction() as tx:
            refusal = await authorize(tx, self._task, self._handler)
            if refusal is not None:
                raise StepRefusedError(refusal)
            if self._handler.lock_rows is not None:
                await self._handler.lock_rows(self._task, tx)
            if not await tx.fence(self._task, self._grant):
                self._lost = True
                raise LeaseLostError("lease lost")
            return await step(tx)

    @asynccontextmanager
    async def external_send(self) -> AsyncIterator[int]:
        """Renew, then allow one outside call carrying the generation.

        Yields:
            int: The generation, for the call's idempotency key or reservation.

        Raises:
            LeaseLostError: If the lease is lost.
            RuntimeError: If another attempt is already in flight on this lease.
        """
        if self._sending:
            raise RuntimeError("an external attempt is already in flight on this lease")
        self._sending = True
        try:
            await self.renew()
            yield self._grant.gen
        finally:
            self._sending = False


class _Delivery:
    """The received message, its latest receipt and the lock that orders queue calls."""

    def __init__(self, queue: MessageQueue, message: QueueMessage) -> None:
        self.queue = queue
        self.message = message
        self.receipt_lost = False
        self._lock = asyncio.Lock()

    async def hide(self, visibility: timedelta) -> None:
        async with self._lock:
            if self.receipt_lost:
                return
            try:
                self.message = await self.queue.hide(self.message, visibility)
            except ReceiptLostError:
                self.receipt_lost = True
            except QueueUnavailableError:
                logger.warning("outbox.queue_unavailable: visibility update")

    async def delete(self) -> None:
        async with self._lock:
            if self.receipt_lost:
                return
            try:
                await self.queue.delete(self.message)
            except ReceiptLostError:
                self.receipt_lost = True
            except QueueUnavailableError:
                # Redelivery finds the row finished and deduplicates.
                logger.warning("outbox.queue_unavailable: delete")


class _Heartbeat:
    """Renews the lease and the message's visibility until stopped."""

    def __init__(self, lease: Lease, delivery: _Delivery, timings: Timings) -> None:
        self._lease = lease
        self._delivery = delivery
        self._timings = timings
        self._task: asyncio.Task[None] | None = None

    def start(self) -> None:
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(self._timings.heartbeat.total_seconds())
            try:
                await self._lease.renew()
            except LeaseLostError:
                return
            except Exception:
                # A failed renewal isn't a lost lease; the next tick or the fence decides.
                logger.warning("outbox.renew_failed")
            # A lost receipt doesn't lose the lease; the database still fences the work.
            await self._delivery.hide(self._timings.visibility)


class _RefusedError(Exception):
    def __init__(self, refusal: str) -> None:
        super().__init__(refusal)
        self.refusal = refusal


class _FenceLostError(Exception):
    pass


class _CountedFailureError(Exception):
    """A :class:`HandlerFailedError` from inside the final transaction, carried out of it."""


async def _handler_step(step: LockRows | None, task: Task, scope: EffectScope) -> None:
    if step is None:
        return
    try:
        await step(task, scope)
    except HandlerFailedError as exc:
        raise _CountedFailureError from exc


def terminal_hooks(handler: Handler | None) -> tuple[LockRows | None, OnTerminal | None]:
    """A handler's DEAD callback and the lock it needs first (both None without one)."""
    if handler is None or handler.on_terminal is None:
        return None, None
    return handler.lock_rows, handler.on_terminal


async def _after_commit(handler: Handler, task: Task, applied: object) -> None:
    if handler.after_commit is None:
        return
    try:
        await handler.after_commit(task, applied)
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Committed already: the outcome stands, and the sweep publishes what was missed.
        logger.warning(
            "outbox.after_commit_failed outbox=%s: %s", task.envelope.outbox_id, type(exc).__name__
        )


async def authorize(tx: WorkerTransaction, task: Task, handler: Handler) -> str | None:
    """Lock a human actor's memberships (or select the service context) and judge them.

    Args:
        tx (WorkerTransaction): The transaction.
        task (Task): The task.
        handler (Handler): Its handler.

    Returns:
        str | None: The refusal, or None if the actor may still cause the task.
    """
    if isinstance(task.actor, HumanActor):
        roles = await tx.lock_actor(task)
    else:
        await tx.use_service_context(task.envelope.tenant_id)
        roles = frozenset()
    return refusal_for(handler, task.actor, roles)


def refusal_for(handler: Handler, actor: TaskActor, roles: frozenset[str]) -> str | None:
    """Decide whether the actor may still cause this task, from live locked roles.

    Args:
        handler (Handler): The task's handler.
        actor (TaskActor): Who the task acts for.
        roles (frozenset[str]): A human actor's live roles in the tenant, as locked.

    Returns:
        str | None: ``actor_revoked`` or ``unauthorized``, or None if allowed.
    """
    if isinstance(actor, ServiceActor):
        return None if actor.name in handler.services else "unauthorized"
    if handler.permission is None:
        return "unauthorized"
    if not roles:
        return "actor_revoked"
    try:
        held = frozenset().union(*(MATRIX[Role(role)] for role in roles))
    except ValueError:
        return "unauthorized"
    return None if handler.permission in held else "unauthorized"


class Consumer:
    """Handles one received work message from start to finish."""

    def __init__(
        self,
        store: WorkerStore,
        queue: MessageQueue,
        key: bytes,
        handlers: Mapping[str, Handler],
        gate: Gate,
        timings: Timings | None = None,
        *,
        admit: Callable[[Task], bool] | None = None,
    ) -> None:
        """Wire the ports.

        Args:
            store (WorkerStore): The worker's database identity.
            queue (MessageQueue): The work queue.
            key (bytes): The envelope key.
            handlers (Mapping[str, Handler]): Handlers by event type.
            gate (Gate): The startup gate.
            timings (Timings | None): Lease and visibility timings.
            admit (Callable[[Task], bool] | None): Whether this execution may acquire a
                task (the live execution bound); a refused one is hidden, never leased.
        """
        self._store = store
        self._queue = queue
        self._key = key
        self._handlers = handlers
        self._gate = gate
        self._timings = timings or Timings()
        self._admit = admit

    async def handle(self, message: QueueMessage) -> Outcome:
        """Process one delivery.

        Args:
            message (QueueMessage): As received.

        Returns:
            Outcome: What happened, for logs and tests.
        """
        if not await self.admitted():
            return "closed"
        delivery = _Delivery(self._queue, message)
        try:
            envelope = open_envelope(message.body, self._key)
        except EnvelopeRejectedError as exc:
            # Untrusted input: never a tenant audit row, only a bounded log line.
            logger.warning(
                "outbox.envelope_rejected reason=%s message=%s",
                exc.reason,
                fingerprint(message.body),
            )
            await delivery.delete()
            return "rejected"
        try:
            outcome = await self._run(envelope, delivery)
        except LeaseLostError:
            outcome = "lease_lost"
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Database, deadline or commit failure: not a verdict, and nothing is counted
            # or acknowledged. The next delivery re-reads the row and decides.
            logger.warning("outbox.retry: %s", type(exc).__name__)
            return "retry"
        logger.info("outbox.%s outbox=%s", outcome, envelope.outbox_id)
        return outcome

    async def admitted(self) -> bool:
        """Ask the gate whether consuming may happen now; the loop asks before receiving.

        Returns:
            bool: False while the window refuses (or can't be read).
        """
        try:
            await self._gate.check(Job.CONSUME)
        except WindowClosedError as exc:
            logger.info("outbox.closed: %s", exc)
            return False
        return True

    async def _run(self, envelope: Envelope, delivery: _Delivery) -> Outcome:
        async with self._store.transaction() as tx:
            row = await tx.load(envelope.tenant_id, envelope.outbox_id)
            early = await self._triage(tx, envelope, row)
        # Queue calls only after the transaction has committed (or ended without writes).
        if early is not None or row is None:
            outcome, action = early or ("missing", "delete")
            if action == "delete":
                await delivery.delete()
            elif action == "defer" and row is not None and row.lease_remaining is not None:
                await delivery.hide(row.lease_remaining + DEFER_MARGIN)
            return outcome
        task = row.task
        if self._admit is not None and not self._admit(task):
            # Not this execution's to take: visible again once it has ended (design §9.3).
            await delivery.hide(CUTOFF_HIDE)
            return "deferred"
        # The window may have closed since receipt: then no new lease, and no ack.
        if not await self.admitted():
            return "closed"
        owner = secrets.token_hex(16)
        async with self._store.transaction() as tx:
            # The compare-and-set re-checks everything the triage read.
            gen = await tx.acquire(task, owner, self._timings.lease_ttl)
        if gen is None:
            return "retry"
        if delivery.message.dequeue_count > DELIVERY_ALERT and row.failure_count == 0:
            logger.warning(
                "outbox.alert kind=deliveries_without_failure outbox=%s", task.envelope.outbox_id
            )
        grant = Grant(owner, gen)
        handler = self._handlers.get(task.envelope.event_type)
        if handler is None:
            # Never run and never reported done: it fails until DEAD, for an admin to see.
            logger.warning("outbox.unknown_handler outbox=%s", task.envelope.outbox_id)
            return await self._failed(task, grant, delivery, None)
        lease = Lease(self._store, task, grant, self._timings.lease_ttl, handler)
        try:
            async with self._store.transaction() as tx:
                await self._authorize(tx, task, handler)
        except _RefusedError as refused:
            return await self._refuse(task, grant, handler, refused.refusal, delivery)
        heartbeat = _Heartbeat(lease, delivery, self._timings)
        heartbeat.start()
        prepared: object = None
        prepare_failed = False
        try:
            prepared = await handler.prepare(task, lease)
        except HandlerFailedError:
            prepare_failed = True
        finally:
            # Stopped before any further write, so no renewal races the outcome.
            await heartbeat.stop()
        if lease.lost:
            return "lease_lost"
        if prepare_failed:
            logger.warning("outbox.handler_failed stage=prepare outbox=%s", task.envelope.outbox_id)
            return await self._failed(task, grant, delivery, handler)
        try:
            async with self._store.transaction() as tx:
                await self._authorize(tx, task, handler)
                await _handler_step(handler.lock_rows, task, tx)
                if not await tx.fence(task, grant):
                    raise _FenceLostError
                try:
                    applied = await handler.apply(task, prepared, tx)
                except HandlerFailedError as exc:
                    raise _CountedFailureError from exc
                await tx.finish(task, None)
        except _RefusedError as refused:
            return await self._refuse(task, grant, handler, refused.refusal, delivery)
        except _FenceLostError:
            return "lease_lost"
        except _CountedFailureError:
            # Reaching here means the rollback completed: a failed rollback replaces this
            # exception, and that is retried without counting.
            logger.warning("outbox.handler_failed stage=apply outbox=%s", task.envelope.outbox_id)
            return await self._failed(task, grant, delivery, handler)
        await _after_commit(handler, task, applied)
        await delivery.delete()
        return "done"

    async def _triage(
        self, tx: WorkerTransaction, envelope: Envelope, row: LoadedRow | None
    ) -> tuple[Outcome, Literal["delete", "defer", "keep"]] | None:
        """Decide a delivery that needs no lease; queue calls happen after commit."""
        if row is None:
            # Another tenant's, pruned, or never existed: nothing trusted to audit.
            return "missing", "delete"
        stored = row.task.envelope
        same_work = (stored.event_type, stored.dedup_key, stored.created_at) == (
            envelope.event_type,
            envelope.dedup_key,
            envelope.created_at,
        )
        if same_work and envelope.replay_count < stored.replay_count:
            return "stale", "delete"
        if not same_work or envelope.replay_count > stored.replay_count:
            # Validly signed but contradicts the authoritative row: audit from the row.
            await tx.audit(row.task, "outbox.envelope_rejected", "REFUSED", "envelope_mismatch")
            return "mismatch", "delete"
        if row.processed or row.status in TERMINAL:
            return "duplicate", "delete"
        if row.lease_remaining is not None:
            return "deferred", "defer"
        if row.failure_count >= MAX_FAILURES:
            # A crash between the last failure and DEAD: finish it, and acknowledge only
            # if this transaction made the row DEAD with its obligation.
            lock, terminal = terminal_hooks(self._handlers.get(stored.event_type))
            if lock is not None:
                await lock(row.task, tx)  # business rows before the outbox row
            if not await tx.complete_dead(row.task):
                return "retry", "keep"
            if terminal is not None:
                await terminal(row.task, tx)  # atomic with the DEAD transition
            await tx.audit(row.task, "outbox.dead", "FAILED", "failure_limit", after="DEAD")
            return "dead", "delete"
        return None

    async def _authorize(self, tx: WorkerTransaction, task: Task, handler: Handler) -> None:
        refusal = await authorize(tx, task, handler)
        if refusal is not None:
            raise _RefusedError(refusal)

    async def _refuse(
        self, task: Task, grant: Grant, handler: Handler, refusal: str, delivery: _Delivery
    ) -> Outcome:
        # Service context: the actor's authority is what was refused. Same lock order.
        async with self._store.transaction() as tx:
            await tx.use_service_context(task.envelope.tenant_id)
            await _handler_step(handler.lock_rows, task, tx)
            if not await tx.fence(task, grant):
                return "lease_lost"
            if handler.on_refused is not None:
                await handler.on_refused(task, refusal, tx)
            await tx.finish(task, refusal)
            await tx.audit(task, "outbox.refused", "REFUSED", refusal, after="DONE")
        await delivery.delete()
        return "refused"

    async def _failed(
        self, task: Task, grant: Grant, delivery: _Delivery, handler: Handler | None
    ) -> Outcome:
        lock, terminal = terminal_hooks(handler)
        async with self._store.transaction() as tx:
            if lock is not None:
                # Business rows before the outbox row, in case this failure is the last.
                await tx.use_service_context(task.envelope.tenant_id)
                await lock(task, tx)
            count = await tx.record_failure(task, grant)
            if count is not None and count >= MAX_FAILURES:
                if terminal is not None:
                    await terminal(task, tx)  # atomic with the DEAD transition
                await tx.audit(task, "outbox.dead", "FAILED", "failure_limit", after="DEAD")
        if count is None:
            return "lease_lost"
        if count >= MAX_FAILURES:
            await delivery.delete()
            return "dead"
        await delivery.hide(self._timings.failure_backoff * count)
        return "failed"
