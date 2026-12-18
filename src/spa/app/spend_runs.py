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

from spa.app.ledger_store import (
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerUnavailableError,
    Op,
    Replace,
)
from spa.app.prices import run_ceiling
from spa.app.spend import RETRIES, Ledger, Refused, month_row, res_row, run_row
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


@dataclass(frozen=True)
class Closed:
    """A close's result: ``done`` once the final transfer committed."""

    done: bool
    outcome: str | None
    reason: str | None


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

        Raises:
            ClaimUnavailableError: If this attempt's run exists but is expired,
                terminal or another tenant's.
            LedgerUnavailableError: If the store can't be reached.
        """
        rid = run_id(tenant_id, investigation_id, run_no, attempt)
        for _ in range(RETRIES):
            now = self._ledger.clock()
            key = month_key(now)
            rows = await self._store.get([month_row(key), run_row(str(rid))])
            existing = rows.get(run_row(str(rid)))
            if existing is not None:
                run = Run.from_doc(existing.doc)
                if (
                    run.state is not RunState.CLAIMED
                    or now >= datetime.fromisoformat(run.claim_deadline)
                    or (run.tenant, run.investigation) != (str(tenant_id), str(investigation_id))
                ):
                    raise ClaimUnavailableError
                run.outbox_id, run.lease_gen = str(outbox_id), lease_gen
                try:
                    await self._store.transact([Replace(existing.key, run.to_doc(), existing.etag)])
                except LedgerConflictError:
                    continue
                return Claimed(rid, run.generation)
            if month_end(key) - now < CLAIM_WINDOW + RUN_WALL_CLOCK + CLEANUP_GRACE:
                # A run must finish inside its claim's month; retry after the boundary.
                raise ClaimUnavailableError
            found = rows.get(month_row(key))
            if found is None:
                return Deferred("disabled")
            month = Month.from_doc(found.doc)
            if month.state is not MonthState.OPEN or not month.enabled:
                return Deferred("disabled")
            if await self._ledger.health_problem(month):
                return Deferred("disabled")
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
        ``lease_gen`` was interrupted: it is rebound, so the old invocation can't
        dispatch again, and the caller closes it.

        Raises:
            Refused: If the run belongs to another tenant or another outbox row.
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
            if run.state is RunState.CLOSING:
                return Takeover(TakeoverKind.CLOSING, run.generation)
            kind = TakeoverKind.STARTED
            if run.state is RunState.CLAIMED:
                if now >= datetime.fromisoformat(run.claim_deadline):
                    return Takeover(TakeoverKind.MISSING)
                run.state = RunState.RUNNING
                run.dispatch_deadline = (now + RUN_WALL_CLOCK).isoformat()
                run.cleanup_deadline = (now + RUN_WALL_CLOCK + CLEANUP_GRACE).isoformat()
            elif run.outbox_id != str(outbox_id):
                raise Refused("run_binding")
            elif run.lease_gen == lease_gen:
                return Takeover(TakeoverKind.STARTED, run.generation)
            elif lease_gen < run.lease_gen:
                raise Refused("stale_lease")  # an older delivery never takes over a newer one
            else:
                kind = TakeoverKind.INTERRUPTED
            run.outbox_id, run.lease_gen = str(outbox_id), lease_gen
            try:
                await self._store.transact([Replace(found.key, run.to_doc(), found.etag)])
            except LedgerConflictError:
                continue
            return Takeover(kind, run.generation)
        raise LedgerUnavailableError

    async def close(
        self, rid: UUID, outcome: str, reason: str | None, *, wait: bool = True
    ) -> Closed:
        """Close a run: stop dispatch, release unsent children, then transfer once.

        Resumable: a crash at any step is finished by the next takeover or the reconciler.
        The first recorded outcome wins.

        Args:
            rid (UUID): The run.
            outcome (str): The investigation outcome to record.
            reason (str | None): Its safe reason code.
            wait (bool): Wait for sent children (until the cleanup deadline).

        Returns:
            Closed: ``done`` once the final transfer committed.
        """
        key = run_row(str(rid))
        while True:
            found = (await self._store.get([key])).get(key)
            if found is None:
                return Closed(done=True, outcome=None, reason=None)
            run = Run.from_doc(found.doc)
            if run.state is RunState.CLOSED:
                return Closed(done=True, outcome=run.outcome, reason=run.reason)
            if run.state is not RunState.CLOSING:
                run.state = RunState.CLOSING
                run.outcome, run.reason = run.outcome or outcome, run.reason or reason
                try:
                    await self._store.transact([Replace(key, run.to_doc(), found.etag)])
                except LedgerConflictError:
                    continue
                continue
            for child in await self._children(run.id):
                if child.state is ResState.RESERVED:
                    await self._ledger.release(child.id)
            found = (await self._store.get([key])).get(key)
            if found is None:
                continue
            run = Run.from_doc(found.doc)
            if run.open > 0:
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
        rows = await self._store.get([month_row(run.month)])
        month_found = rows.get(month_row(run.month))
        run.state, run.transferred = RunState.CLOSED, True
        ops: list[Op] = [Replace(run_row(run.id), run.to_doc(), etag)]
        if month_found is not None:
            month = Month.from_doc(month_found.doc)
            if month.generation == run.generation:
                dev = month.counters(Allocation.DEV)
                dev.encumbered -= run.budget
                dev.unknown += run.unknown
                dev.settled += run.settled
                if run.unknown + run.settled > run.budget or month.over_cap():
                    month.disable_for_overrun(month.price_version)
                ops.append(Replace(month_found.key, month.to_doc(), month_found.etag))
        try:
            await self._store.transact(ops)
        except LedgerConflictError:
            return False
        return True

    async def reconcile(self) -> dict[str, int]:
        """Resolve everything past its deadline; never release a sent attempt (L3).

        Returns:
            dict[str, int]: How many reservations became unknown or released, and how
            many runs were closed or left closing.
        """
        now = self._ledger.clock()
        counts = {"unknown": 0, "released": 0, "closed": 0, "closing": 0}
        async for versioned in self._store.scan("res:"):
            res = Reservation.from_doc(versioned.doc)
            if now < datetime.fromisoformat(res.deadline):
                continue
            try:
                if res.state is ResState.SENT:
                    await self._ledger.unknown(res.id)
                    counts["unknown"] += 1
                elif res.state is ResState.RESERVED:
                    await self._ledger.release(res.id)
                    counts["released"] += 1
            except (LedgerUnavailableError, Refused):
                counts["skipped"] = counts.get("skipped", 0) + 1  # one bad row never stops the rest
        async for versioned in self._store.scan("devrun:"):
            run = Run.from_doc(versioned.doc)
            expired = run.state is RunState.CLAIMED and now >= datetime.fromisoformat(
                run.claim_deadline
            )
            dead = run.state is RunState.RUNNING and now >= datetime.fromisoformat(
                run.cleanup_deadline or run.claim_deadline
            )
            if expired or dead or run.state is RunState.CLOSING:
                reason = "claim_expired" if expired else "run_interrupted"
                try:
                    closed = await self.close(UUID(run.id), "FAILED", reason, wait=False)
                except (LedgerUnavailableError, Refused):
                    counts["skipped"] = counts.get("skipped", 0) + 1
                    continue
                counts["closed" if closed.done else "closing"] += 1
        return counts


async def resume_reservation_check(ledger: Ledger, res_id: str) -> bool:
    """Whether a reservation exists (a lost reserve response is resolved by this)."""
    return res_row(res_id) in await ledger.store.get([res_row(res_id)])
