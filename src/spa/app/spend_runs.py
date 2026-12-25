"""Development runs on the ledger: claim, takeover, close and the reconciler (§6.5, §14.3).

A run claims the run ceiling as an encumbrance and one of the day's 60 runs. Its
identity is tenant-qualified and deterministic, so a retry finds the same claim. A close
is resumable at every step; the reconciler finishes any run whose deadline passed, so
an abandoned claim, a dead worker or a failed database commit never holds budget for good.
"""

import asyncio
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from typing import Final
from uuid import UUID

from spa.agent.ports import AgentRefusal, RunningRun
from spa.app.ledger_store import (
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerUnavailableError,
    Op,
    Replace,
    Versioned,
)
from spa.app.prices import run_ceiling
from spa.app.spend import (
    RETRIES,
    Ledger,
    LedgerGate,
    Refused,
    audit_insert,
    month_row,
    overrun_audit,
    res_row,
    run_row,
)
from spa.domain.ledger import (
    CLAIM_WINDOW,
    CLEANUP_GRACE,
    RUN_WALL_CLOCK,
    Allocation,
    Month,
    MonthState,
    Reservation,
    ResState,
    Run,
    RunState,
    admission_problem,
    month_end,
    month_key,
    run_id,
    utc_day,
)

CLOSE_POLL: Final = 0.5
"""Seconds between checks while a close waits for sent children."""
_OUTSTANDING: Final = (ResState.RESERVED, ResState.SENT)
_BAD_ROW: Final = (ValueError, KeyError, TypeError)
"""A malformed entity: skipped by recovery, reported by the comparison."""


class ClaimUnavailableError(Exception):
    """A matching claim is expired, terminal or foreign: transient for the caller."""


@dataclass(frozen=True)
class Claimed:
    """The run is claimed for this delivery."""

    run_id: UUID
    generation: int


@dataclass(frozen=True)
class Deferred:
    """No claim: ``disabled`` (kill switch, health, no month) or ``budget``."""

    reason: str


class TakeoverKind(StrEnum):
    """What a run delivery found."""

    STARTED = "started"
    INTERRUPTED = "interrupted"
    CLOSING = "closing"
    CLOSED = "closed"
    MISSING = "missing"


@dataclass(frozen=True)
class Takeover:
    """A takeover's result; for ``CLOSED``, the recorded outcome to replay."""

    kind: TakeoverKind
    generation: int = 0
    outcome: str | None = None
    reason: str | None = None
    cleanup_deadline: datetime | None = None
    """The run's original cleanup deadline, for a bounded close retry; never extended."""


@dataclass(frozen=True)
class Closed:
    """A close's result: ``done`` once the final transfer committed."""

    done: bool
    outcome: str | None
    reason: str | None


def _cleanup(run: Run) -> datetime | None:
    return datetime.fromisoformat(run.cleanup_deadline) if run.cleanup_deadline else None


class Runs:
    """Run operations over one :class:`Ledger`."""

    def __init__(self, ledger: Ledger, *, close_poll: float = CLOSE_POLL) -> None:
        """Wire the run operations.

        Args:
            ledger (Ledger): The ledger.
            close_poll (float): Seconds between checks while a close waits.
        """
        self._ledger = ledger
        self._store = ledger.store
        self._poll = close_poll

    def gate(self) -> LedgerGate:
        """The spend gate over this same ledger, for the delivery's run (design §9.1).

        Returns:
            LedgerGate: Reservations made through it are this ledger's, as the close sees.
        """
        return LedgerGate(self._ledger)

    def now(self) -> datetime:
        """The ledger's clock, which every run deadline is measured with.

        Returns:
            datetime: UTC now, as the ledger reads it.
        """
        return self._ledger.clock()

    def _audit(self, run: Run, action: str, **detail: object) -> Op:
        return audit_insert(
            self._ledger.clock(), self._ledger.caller, action, run.month, run=run.id, **detail
        )

    async def claim(
        self,
        tenant_id: UUID,
        investigation_id: UUID,
        run_no: int,
        attempt: int,
        outbox_id: UUID,
        lease_gen: int,
    ) -> Claimed | Deferred:
        """Claim the run ceiling and one of today's runs, idempotently.

        A retry of the same delivery (same outbox row, same or newer lease) reuses its
        claim under the same live checks as a new one; nothing else does.

        Raises:
            ClaimUnavailableError: If this attempt's run exists but is expired, terminal,
                another tenant's or delivery's, from an older lease or an earlier
                generation, or the month ends too soon for a run.
            LedgerUnavailableError: If the store can't be reached.
        """
        rid = run_id(tenant_id, investigation_id, run_no, attempt)
        for _ in range(RETRIES):
            now = self._ledger.clock()
            key = month_key(now)
            rows = await self._store.get([month_row(key), run_row(str(rid))])
            existing = rows.get(run_row(str(rid)))
            if month_end(key) - now < CLAIM_WINDOW + RUN_WALL_CLOCK + CLEANUP_GRACE:
                # A run must finish inside its claim's month; retry after the boundary.
                raise ClaimUnavailableError
            found = rows.get(month_row(key))
            month = Month.from_doc(found.doc) if found else None
            if month is None or month.state is not MonthState.OPEN or not month.enabled:
                return Deferred("disabled")
            if await self._ledger.health_problem(month):
                return Deferred("disabled")
            if existing is not None or found is None:
                if existing is None:
                    return Deferred("disabled")
                run = Run.from_doc(existing.doc)
                if (
                    run.state is not RunState.CLAIMED
                    or now >= datetime.fromisoformat(run.claim_deadline)
                    or (run.tenant, run.investigation) != (str(tenant_id), str(investigation_id))
                    or run.outbox_id != str(outbox_id)
                    or lease_gen < run.lease_gen
                    or run.generation != month.generation
                ):
                    raise ClaimUnavailableError
                if run.lease_gen == lease_gen:
                    return Claimed(rid, run.generation)
                run.lease_gen = lease_gen  # the same delivery, redelivered: no new debit
                try:
                    await self._store.transact([Replace(existing.key, run.to_doc(), existing.etag)])
                except LedgerConflictError:
                    continue
                return Claimed(rid, run.generation)
            month.roll_day(utc_day(now))
            budget = run_ceiling(month.price_version)
            month.day_agent_runs += 1
            month.counters(Allocation.DEV).encumbered += budget
            if admission_problem(month, None, None, None):
                return Deferred("budget")
            run = Run.claimed(
                tenant_id,
                investigation_id,
                run_no,
                attempt,
                outbox_id,
                lease_gen,
                budget=budget,
                now=now,
                month=key,
                generation=month.generation,
            )
            try:
                await self._store.transact(
                    [
                        Replace(found.key, month.to_doc(), found.etag),
                        Insert(run_row(run.id), run.to_doc()),
                        self._audit(run, "run_claim"),
                    ]
                )
                return Claimed(rid, month.generation)
            except (LedgerConflictError, LedgerExistsError):
                continue
            except LedgerUnavailableError:
                continue  # a lost response: the re-read finds the claim if it committed
        raise LedgerUnavailableError

    async def take_over(
        self, rid: UUID, tenant_id: UUID, outbox_id: UUID, lease_gen: int
    ) -> Takeover:
        """Bind the run to this delivery; tell it what it found.

        A ``CLAIMED`` run starts here. A ``RUNNING`` run on this outbox row with an older
        ``lease_gen`` was interrupted: in one write it is rebound, so the old invocation
        can't dispatch or close, and moved to ``CLOSING`` as ``FAILED(run_interrupted)``,
        so a crash right after is still recoverable. A newer delivery also takes over a
        ``CLOSING`` run, to finish it.

        Raises:
            Refused: If the run belongs to another tenant or outbox row, or the lease is
                older than the run's.
        """
        for _ in range(RETRIES):
            now = self._ledger.clock()
            found = (await self._store.get([run_row(str(rid))])).get(run_row(str(rid)))
            if found is None:
                return Takeover(TakeoverKind.MISSING)
            run = Run.from_doc(found.doc)
            if run.tenant != str(tenant_id):
                raise Refused("run_tenant")
            if run.state is RunState.CLOSED:
                return Takeover(TakeoverKind.CLOSED, run.generation, run.outcome, run.reason)
            ops: list[Op] = []
            if run.state is RunState.CLAIMED:
                if now >= datetime.fromisoformat(run.claim_deadline):
                    return Takeover(TakeoverKind.MISSING)
                kind = TakeoverKind.STARTED
                run.state = RunState.RUNNING
                run.dispatch_deadline = (now + RUN_WALL_CLOCK).isoformat()
                run.cleanup_deadline = (now + RUN_WALL_CLOCK + CLEANUP_GRACE).isoformat()
                ops.append(self._audit(run, "run_start"))
            elif run.outbox_id != str(outbox_id):
                raise Refused("run_binding")
            elif lease_gen < run.lease_gen:
                raise Refused("stale_lease")  # an older delivery never takes over a newer one
            elif run.state is RunState.CLOSING:
                if lease_gen == run.lease_gen:
                    return Takeover(
                        TakeoverKind.CLOSING, run.generation, cleanup_deadline=_cleanup(run)
                    )
                kind = TakeoverKind.CLOSING
            elif lease_gen == run.lease_gen:
                return Takeover(
                    TakeoverKind.STARTED, run.generation, cleanup_deadline=_cleanup(run)
                )
            else:
                kind = TakeoverKind.INTERRUPTED
                run.state = RunState.CLOSING
                run.outcome, run.reason = "FAILED", "run_interrupted"
                ops.append(self._audit(run, "run_closing", outcome="FAILED"))
            run.outbox_id, run.lease_gen = str(outbox_id), lease_gen
            try:
                await self._store.transact([Replace(found.key, run.to_doc(), found.etag), *ops])
            except LedgerConflictError:
                continue
            return Takeover(kind, run.generation, cleanup_deadline=_cleanup(run))
        raise LedgerUnavailableError

    async def running(
        self, run_id: UUID, tenant_id: UUID, outbox_id: UUID, lease_gen: int
    ) -> RunningRun | AgentRefusal:
        """The agent's run authority: the run row, read and never written.

        Args:
            run_id (UUID): The ledger run id.
            tenant_id (UUID): The task's tenant.
            outbox_id (UUID): The task's outbox row.
            lease_gen (int): The runner's own lease generation.

        Returns:
            RunningRun | AgentRefusal: Its generation and original deadline when it is
            ``RUNNING`` for exactly this tenant, outbox row and lease; ``run_not_owned``
            if any of those differ; ``run_not_started`` if missing or not running.
        """
        found = (await self._store.get([run_row(str(run_id))])).get(run_row(str(run_id)))
        if found is None:
            return AgentRefusal.RUN_NOT_STARTED
        run = Run.from_doc(found.doc)
        if (run.tenant, run.outbox_id, run.lease_gen) != (
            str(tenant_id),
            str(outbox_id),
            lease_gen,
        ):
            return AgentRefusal.RUN_NOT_OWNED
        if run.state is not RunState.RUNNING or run.dispatch_deadline is None:
            return AgentRefusal.RUN_NOT_STARTED
        return RunningRun(run.generation, datetime.fromisoformat(run.dispatch_deadline))

    async def close(
        self,
        rid: UUID,
        outcome: str,
        reason: str | None,
        *,
        outbox_id: UUID,
        lease_gen: int,
        wait: bool = True,
    ) -> Closed:
        """Close a run by the delivery bound to it: stop dispatch, release, transfer once.

        The first recorded outcome wins. A caller whose binding is no longer the run's
        (an interrupted or stale delivery) is refused; the reconciler's :meth:`recover`
        finishes runs nobody owns any more.

        Args:
            rid (UUID): The run.
            outcome (str): The investigation outcome to record.
            reason (str | None): Its safe reason code.
            outbox_id (UUID): The calling delivery's outbox row.
            lease_gen (int): That row's lease generation.
            wait (bool): Wait for sent children (until the cleanup deadline).

        Returns:
            Closed: ``done`` once the final transfer committed.

        Raises:
            Refused: If the run is bound to another delivery.
        """
        key = run_row(str(rid))
        while True:
            found = (await self._store.get([key])).get(key)
            if found is None:
                return Closed(done=True, outcome=None, reason=None)
            run = Run.from_doc(found.doc)
            if (run.outbox_id, run.lease_gen) != (str(outbox_id), lease_gen):
                raise Refused("run_binding")
            if run.state is RunState.CLOSED:
                return Closed(done=True, outcome=run.outcome, reason=run.reason)
            if run.state is RunState.CLOSING or await self._begin_close(found, outcome, reason):
                return await self._finish(key, wait=wait)

    async def recover(self, rid: UUID, *, wait: bool = False) -> Closed | None:
        """Finish a run nobody owns any more: expired, dead or stranded in ``CLOSING``.

        Returns:
            Closed | None: The close, or None when the run isn't due for recovery.
        """
        key = run_row(str(rid))
        while True:
            found = (await self._store.get([key])).get(key)
            if found is None:
                return None
            run = Run.from_doc(found.doc)
            now = self._ledger.clock()
            reason: str | None = None
            if run.state is RunState.CLOSED:
                return Closed(done=True, outcome=run.outcome, reason=run.reason)
            if run.state is RunState.CLAIMED:
                if now < datetime.fromisoformat(run.claim_deadline):
                    return None
                reason = "claim_expired"
            elif run.state is RunState.RUNNING:
                if now < datetime.fromisoformat(run.cleanup_deadline or run.claim_deadline):
                    return None
                reason = "run_interrupted"
            if run.state is RunState.CLOSING or await self._begin_close(found, "FAILED", reason):
                return await self._finish(key, wait=wait)

    async def _begin_close(self, found: Versioned, outcome: str, reason: str | None) -> bool:
        """``CLOSING`` with the outcome, under the run's ETag; False on a conflict."""
        run = Run.from_doc(found.doc)
        run.state = RunState.CLOSING
        run.outcome, run.reason = run.outcome or outcome, run.reason or reason
        try:
            await self._store.transact(
                [
                    Replace(found.key, run.to_doc(), found.etag),
                    self._audit(run, "run_closing", outcome=run.outcome),
                ]
            )
        except LedgerConflictError:
            return False
        return True

    async def _finish(self, key: str, *, wait: bool) -> Closed:
        """Release unsent children, wait until none is outstanding, then transfer once."""
        while True:
            found = (await self._store.get([key])).get(key)
            if found is None:
                return Closed(done=True, outcome=None, reason=None)
            run = Run.from_doc(found.doc)
            if run.state is RunState.CLOSED:
                return Closed(done=True, outcome=run.outcome, reason=run.reason)
            for child in await self._children(run.id):
                if child.state is ResState.RESERVED:
                    await self._ledger.release(child.id)
            # A zero-cost (F0) child can be outstanding at $0: look at states, not money.
            pending = any(c.state in _OUTSTANDING for c in await self._children(run.id))
            found = (await self._store.get([key])).get(key)
            if found is None:
                continue
            run = Run.from_doc(found.doc)
            if run.state is RunState.CLOSED:  # another closer won: report its outcome
                return Closed(done=True, outcome=run.outcome, reason=run.reason)
            if pending or run.open > 0:
                deadline = run.cleanup_deadline or run.claim_deadline
                if not wait or self._ledger.clock() >= datetime.fromisoformat(deadline):
                    return Closed(done=False, outcome=run.outcome, reason=run.reason)
                await asyncio.sleep(self._poll)
                continue
            if await self._transfer(run, found.etag):
                return Closed(done=True, outcome=run.outcome, reason=run.reason)

    async def _children(self, rid: str) -> list[Reservation]:
        return [
            Reservation.from_doc(v.doc)
            async for v in self._store.scan("res:")
            if v.doc.get("run_id") == rid
        ]

    async def _transfer(self, run: Run, etag: str) -> bool:
        """The one financial transfer: only an untransferred ``CLOSING`` run, with its month."""
        if run.state is not RunState.CLOSING or run.transferred:
            return False
        rows = await self._store.get([month_row(run.month)])
        month_found = rows.get(month_row(run.month))
        run.state, run.transferred = RunState.CLOSED, True
        ops: list[Op] = [
            Replace(run_row(run.id), run.to_doc(), etag),
            self._audit(run, "run_closed", outcome=run.outcome),
        ]
        if month_found is not None:
            month = Month.from_doc(month_found.doc)
            if month.generation == run.generation:
                dev = month.counters(Allocation.DEV)
                dev.encumbered -= run.budget
                dev.unknown += run.unknown
                dev.settled += run.settled
                over = run.unknown + run.settled > run.budget or month.over_cap()
                if over and month.disable_for_overrun(month.price_version):
                    ops.append(overrun_audit(self._ledger.clock(), self._ledger.caller, month))
                ops.append(Replace(month_found.key, month.to_doc(), month_found.etag))
        try:
            await self._store.transact(ops)
        except LedgerConflictError:
            return False
        return True

    async def reconcile(self) -> dict[str, int]:
        """Resolve everything past its deadline; never release a sent attempt (L3).

        An unreadable row is counted as skipped and never stops the others; the snapshot
        comparison reports it and keeps admission blocked.

        Returns:
            dict[str, int]: How many reservations became unknown or released, how many
            runs were closed or left closing, and how many rows were skipped.
        """
        now = self._ledger.clock()
        counts = {"unknown": 0, "released": 0, "closed": 0, "closing": 0, "skipped": 0}
        async for versioned in self._store.scan("res:"):
            try:
                res = Reservation.from_doc(versioned.doc)
                if now < datetime.fromisoformat(res.deadline):
                    continue
                if res.state is ResState.SENT:
                    await self._ledger.unknown(res.id)
                    counts["unknown"] += 1
                elif res.state is ResState.RESERVED:
                    await self._ledger.release(res.id)
                    counts["released"] += 1
            except (*_BAD_ROW, LedgerUnavailableError, Refused):
                counts["skipped"] += 1
        async for versioned in self._store.scan("devrun:"):
            if versioned.doc.get("state") == RunState.CLOSED:
                continue
            try:
                closed = await self.recover(UUID(str(versioned.doc["id"])))
            except (*_BAD_ROW, LedgerUnavailableError, Refused):
                counts["skipped"] += 1
                continue
            if closed is not None:
                counts["closed" if closed.done else "closing"] += 1
        return counts


async def resume_reservation_check(ledger: Ledger, res_id: str) -> bool:
    """Whether a reservation exists (a lost reserve response is resolved by this)."""
    return res_row(res_id) in await ledger.store.get([res_row(res_id)])
