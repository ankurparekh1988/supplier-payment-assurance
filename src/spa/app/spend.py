"""The durable spend ledger's call path (contract 11) and the real SpendGate.

Every metered attempt goes reserve → dispatch (``mark_sent``) → settle or unknown. Each
step is one entity-group transaction under ETag conditions. Admission checks every cap;
outcomes never refuse for a cap and disable the month instead. Health from the snapshot
workflow is checked at every admission and dispatch (design §14.2, R161-02).
"""

import hashlib
import re
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping
from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final
from uuid import UUID, uuid4

from spa.app.ai import (
    AiOperation,
    Attempt,
    GateRefusedError,
    RefusalReason,
    TextRecords,
    Ticket,
    TokenUsage,
    Usage,
)
from spa.app.ledger_store import (
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerStore,
    LedgerUnavailableError,
    Op,
    Replace,
    SnapshotStore,
    Touch,
    Versioned,
)
from spa.app.prices import PRICE_VERSION, actual_cost, counted_units, max_cost
from spa.domain.ledger import (
    Allocation,
    Counters,
    Month,
    MonthState,
    Quota,
    Reservation,
    ResState,
    Run,
    RunState,
    admission_problem,
    in_blackout,
    month_key,
    utc_day,
)

ATTEMPT_DEADLINES: Final[Mapping[AiOperation, timedelta]] = {
    AiOperation.SHIELD: timedelta(seconds=10),
    AiOperation.PII: timedelta(seconds=10),
    AiOperation.EMBEDDINGS: timedelta(seconds=20),
    AiOperation.CHAT: timedelta(seconds=60),
}
"""The transport's absolute attempt deadlines (``metered.DEADLINES``)."""
DEADLINE_MARGIN: Final = timedelta(seconds=30)
HEALTH_MAX_AGE: Final = timedelta(hours=48)
HEALTH_SKEW: Final = timedelta(minutes=5)
RETRIES: Final = 5
SERVICES: Final[Mapping[AiOperation, str]] = {
    AiOperation.SHIELD: "content_safety",
    AiOperation.PII: "language",
}
"""F0 services by operation; their calls bill records, not money."""
MODEL_CALLS: Final = frozenset({AiOperation.CHAT, AiOperation.EMBEDDINGS})
SELFTEST_PURPOSE: Final = "selftest"
"""The owner's selftest reserves at most 1 micro-USD and releases it."""
_REQUEST_ID: Final = re.compile(r"[A-Za-z0-9-]{1,64}")


class Refused(Exception):  # noqa: N818 - a verdict, not an error
    """The ledger refused; carries a reason code only.

    Attributes:
        reason (str): Why.
        quota (bool): Whether an F0 quota or daily record count refused.
    """

    def __init__(self, reason: str, *, quota: bool = False) -> None:
        """Keep the reason."""
        super().__init__(reason)
        self.reason = reason
        self.quota = quota


@dataclass(frozen=True)
class RunScope:
    """A run-scoped spend: the claimed run and the delivery executing it.

    Attributes:
        tenant_id (UUID): The run's tenant.
        run_id (UUID): The tenant-qualified run identity.
        outbox_id (UUID): The delivery's outbox row.
        lease_gen (int): That row's lease generation.
        generation (int): The month generation the run was claimed under.
        renew (Callable[[], Awaitable[None]]): Fenced lease renewal; raises when lost.
    """

    tenant_id: UUID
    run_id: UUID
    outbox_id: UUID
    lease_gen: int
    generation: int
    renew: Callable[[], Awaitable[None]] = field(compare=False)


@dataclass(frozen=True)
class DirectScope:
    """A direct (non-run) spend for a purpose the month's budget names."""

    purpose: str


Scope = RunScope | DirectScope


@dataclass
class _Holder:
    scope: Scope
    closed: bool = False


_SCOPE: ContextVar[_Holder | None] = ContextVar("spend_scope", default=None)


@asynccontextmanager
async def spend_scope(scope: Scope) -> AsyncIterator[None]:
    """Make ``scope`` the spend scope of the calls inside; closed for good on exit.

    A task created inside inherits the scope, but once the block exits every use of it
    refuses, so a straggler can't spend under a run that has moved on.

    Args:
        scope (Scope): The run or direct scope.

    Yields:
        None
    """
    holder = _Holder(scope)
    token = _SCOPE.set(holder)
    try:
        yield
    finally:
        holder.closed = True
        _SCOPE.reset(token)


def current_scope() -> Scope:
    """The live scope, or raise :class:`Refused`."""
    holder = _SCOPE.get()
    if holder is None or holder.closed:
        raise Refused("no_scope")
    return holder.scope


def valid_request_id(value: str | None) -> str | None:
    """A provider request id kept only when well formed (as in the ``spa.ai`` records)."""
    return value if value is not None and _REQUEST_ID.fullmatch(value) else None


def month_row(key: str) -> str:
    """The month row's key."""
    return f"month:{key}"


def quota_row(service: str, key: str) -> str:
    """An F0 quota row's key."""
    return f"quota:{service}:{key}"


def run_row(run_id: str) -> str:
    """A run's key."""
    return f"devrun:{run_id}"


def res_row(res_id: str) -> str:
    """A reservation's key."""
    return f"res:{res_id}"


def audit_insert(now: datetime, who: str, action: str, month: str, **detail: Any) -> Insert:
    """An audit entity, written in the same transaction as the change it records."""
    key = f"audit:{now.isoformat()}:{uuid4()}"
    return Insert(key, {"who": who, "action": action, "month": month, "detail": detail})


class Ledger:
    """The ledger's operations for one caller identity."""

    def __init__(
        self,
        store: LedgerStore,
        snapshots: SnapshotStore,
        *,
        clock: Callable[[], datetime] = lambda: datetime.now(UTC),
        caller: str,
    ) -> None:
        """Wire the ledger.

        Args:
            store (LedgerStore): The table.
            snapshots (SnapshotStore): The snapshot container (health is read here).
            clock (Callable[[], datetime]): UTC now.
            caller (str): This process's identity, recorded on every reservation.
        """
        self.store = store
        self.snapshots = snapshots
        self.clock = clock
        self.caller = caller
        self.blocked: str | None = None
        """Set when this execution's comparison was uncertain: nothing is admitted."""

    # --- reads ------------------------------------------------------------------------

    async def read_month(self, key: str) -> tuple[Month, str] | None:
        """The month row and its ETag."""
        found = (await self.store.get([month_row(key)])).get(month_row(key))
        return (Month.from_doc(found.doc), found.etag) if found else None

    async def health_problem(self, month: Month) -> str | None:
        """Why health doesn't admit spending in ``month`` now, or None (R161-02)."""
        if self.blocked is not None:
            return self.blocked
        try:
            health = await self.snapshots.health()
            latest = await self.snapshots.latest_id()
        except LedgerUnavailableError:
            return "health_unreadable"
        if health is None:
            return "health_missing"
        if health.status != "OK":
            return f"health_{health.status.lower()}"
        checked = datetime.fromisoformat(health.checked_at)
        if self.clock() - checked > HEALTH_MAX_AGE:
            return "health_stale"
        if checked > self.clock() + HEALTH_SKEW:
            return "health_future"
        if health.generations.get(month.key) != month.generation:
            return "health_generation"
        if health.snapshot_id is None or health.snapshot_id != latest:
            return "health_snapshot"
        return None

    # --- reserve ----------------------------------------------------------------------

    async def reserve(self, attempt: Attempt) -> str:
        """Reserve the attempt's maximum under the current spend scope.

        Args:
            attempt (Attempt): The exact bounded request.

        Returns:
            str: The reservation id.

        Raises:
            Refused: If any rule refuses.
            LedgerUnavailableError: If the store can't be reached.
        """
        scope = current_scope()
        res_id = str(uuid4())
        for _ in range(RETRIES):
            now = self.clock()
            if in_blackout(now):
                raise Refused("blackout")
            try:
                ops = await self._reservation(attempt, scope, res_id, now)
                await self.store.transact(ops)
                return res_id
            except (LedgerConflictError, LedgerExistsError):
                if res_row(res_id) in await self.store.get([res_row(res_id)]):
                    return res_id
                continue
            except LedgerUnavailableError:
                # A lost response: the reservation either committed or didn't (L11).
                if res_row(res_id) in await self.store.get([res_row(res_id)]):
                    return res_id
                continue
        raise Refused("contention")

    async def _reservation(
        self, attempt: Attempt, scope: Scope, res_id: str, now: datetime
    ) -> list[Op]:
        key = month_key(now)
        operation = attempt.operation
        service = SERVICES.get(operation)
        run_key = run_row(str(scope.run_id)) if isinstance(scope, RunScope) else None
        keys = [month_row(key)] + ([run_key] if run_key else [])
        if service:
            keys.append(quota_row(service, key))
        rows = await self.store.get(keys)
        if month_row(key) not in rows:
            raise Refused("no_month")
        month = Month.from_doc(rows[month_row(key)].doc)
        if month.state is not MonthState.OPEN or not month.enabled:
            raise Refused("disabled")
        if month.price_version != PRICE_VERSION:
            raise Refused("price_version")
        if problem := await self.health_problem(month):
            raise Refused(problem)
        run: Run | None = None
        if isinstance(scope, RunScope):
            run = self._check_run(rows.get(run_key or ""), scope, month, now)
        elif operation is AiOperation.CHAT:
            raise Refused("direct_chat")
        quota: Quota | None = None
        if service:
            found = rows.get(quota_row(service, key))
            if found is None:
                raise Refused("quota_missing")
            quota = Quota.from_doc(found.doc)
        try:
            cost = max_cost(attempt, month.price_version)
            counted = counted_units(attempt)
        except ValueError:
            raise Refused("unreadable") from None
        purpose = "run"
        if isinstance(scope, DirectScope):
            purposes = {**month.direct_purposes, SELFTEST_PURPOSE: 1}
            if scope.purpose not in purposes:
                raise Refused("purpose")
            if cost > purposes[scope.purpose]:
                raise Refused("purpose_max")
            purpose = scope.purpose
        month.roll_day(utc_day(now))
        if run is not None:
            run.open += cost
            run.calls += operation in MODEL_CALLS
        else:
            month.counters(Allocation.DEV).direct_open += cost
        units = (attempt.text_records or 0) if service else 0
        if quota is not None and service is not None:
            quota.reserved += units
            month.day_f0[service] = month.day_f0.get(service, 0) + units
        if problem := admission_problem(month, run, quota, service):
            raise Refused(problem, quota=problem in ("quota", "day_records"))
        reservation = Reservation(
            id=res_id,
            month=key,
            generation=month.generation,
            price_version=month.price_version,
            allocation=Allocation.DEV,
            purpose=purpose,
            operation=operation.value,
            caller=self.caller,
            fingerprint=hashlib.sha256(attempt.body).hexdigest(),
            counted_units=counted,
            quota_units=units,
            service=service,
            max_cost=cost,
            deadline=(now + ATTEMPT_DEADLINES[operation] + DEADLINE_MARGIN).isoformat(),
            day=month.day,
        )
        if isinstance(scope, RunScope):
            reservation.tenant = str(scope.tenant_id)
            reservation.run_id = str(scope.run_id)
            reservation.outbox_id = str(scope.outbox_id)
            reservation.lease_gen = scope.lease_gen
        ops: list[Op] = [Replace(month_row(key), month.to_doc(), rows[month_row(key)].etag)]
        if run is not None and run_key:
            ops.append(Replace(run_key, run.to_doc(), rows[run_key].etag))
        if quota is not None and service:
            ops.append(Replace(quota_row(service, key), quota.to_doc(), rows[keys[-1]].etag))
        ops.append(Insert(res_row(res_id), reservation.to_doc()))
        return ops

    @staticmethod
    def _check_run(found: Versioned | None, scope: RunScope, month: Month, now: datetime) -> Run:
        if found is None:
            raise Refused("no_run")
        run = Run.from_doc(found.doc)
        if run.tenant != str(scope.tenant_id):
            raise Refused("run_tenant")
        if run.month != month.key:
            raise Refused("run_month")  # liability stays in the run's own month
        if run.state is not RunState.RUNNING:
            raise Refused("run_state")
        if (run.outbox_id, run.lease_gen) != (str(scope.outbox_id), scope.lease_gen):
            raise Refused("run_binding")
        if not run.generation == month.generation == scope.generation:
            raise Refused("generation")
        if run.dispatch_deadline is None or now >= datetime.fromisoformat(run.dispatch_deadline):
            raise Refused("run_deadline")
        return run

    # --- dispatch ---------------------------------------------------------------------

    async def dispatch(self, res_id: str, scope: Scope, fingerprint: str, token_hash: str) -> bool:
        """Durably mark the reservation SENT, conditional on month, run and reservation.

        Args:
            res_id (str): The reservation.
            scope (Scope): The scope it was reserved under.
            fingerprint (str): SHA-256 of the body about to be sent.
            token_hash (str): SHA-256 of this invocation's one-shot nonce.

        Returns:
            bool: True only when ``SENT`` is confirmed with this invocation's token and
            every local check still holds. Nothing may be sent otherwise.
        """
        for _ in range(RETRIES):
            now = self.clock()
            try:
                ops = await self._dispatch_ops(res_id, scope, fingerprint, token_hash, now)
            except Refused:
                return False
            except LedgerUnavailableError:
                return False
            if ops is None:  # already SENT with this token: a lost response
                break
            try:
                await self.store.transact(ops)
                break
            except LedgerConflictError:
                continue
            except (LedgerUnavailableError, LedgerExistsError):
                if not await self._sent_with(res_id, token_hash):
                    return False
                break
        else:
            return False
        reservation = await self._reservation_doc(res_id)
        if reservation is None:
            return False
        now = self.clock()
        return (
            month_key(now) == reservation.month
            and not in_blackout(now)
            and now < datetime.fromisoformat(reservation.deadline)
        )

    async def _reservation_doc(self, res_id: str) -> Reservation | None:
        found = (await self.store.get([res_row(res_id)])).get(res_row(res_id))
        return Reservation.from_doc(found.doc) if found else None

    async def _sent_with(self, res_id: str, token_hash: str) -> bool:
        try:
            reservation = await self._reservation_doc(res_id)
        except LedgerUnavailableError:
            return False
        return (
            reservation is not None
            and reservation.state is ResState.SENT
            and reservation.dispatch_token_hash == token_hash
        )

    async def _dispatch_ops(
        self, res_id: str, scope: Scope, fingerprint: str, token_hash: str, now: datetime
    ) -> list[Op] | None:
        found = (await self.store.get([res_row(res_id)])).get(res_row(res_id))
        if found is None:
            raise Refused("no_reservation")
        res = Reservation.from_doc(found.doc)
        if res.state is ResState.SENT and res.dispatch_token_hash == token_hash:
            return None
        if res.state is not ResState.RESERVED:
            raise Refused("state")
        if res.caller != self.caller or res.fingerprint != fingerprint:
            raise Refused("binding")
        keys = [month_row(res.month)] + ([run_row(res.run_id)] if res.run_id else [])
        rows = await self.store.get(keys)
        if month_row(res.month) not in rows:
            raise Refused("no_month")
        month = Month.from_doc(rows[month_row(res.month)].doc)
        if month.state is not MonthState.OPEN or not month.enabled:
            raise Refused("disabled")
        if (res.generation, res.price_version) != (month.generation, month.price_version):
            raise Refused("generation")
        if problem := await self.health_problem(month):
            raise Refused(problem)
        if month_key(now) != res.month or in_blackout(now):
            raise Refused("blackout")
        if now >= datetime.fromisoformat(res.deadline):
            raise Refused("deadline")
        ops: list[Op] = []
        if isinstance(scope, RunScope):
            binding = (str(scope.tenant_id), str(scope.run_id), str(scope.outbox_id))
            if (res.tenant, res.run_id, res.outbox_id) != binding:
                raise Refused("binding")
            if res.lease_gen != scope.lease_gen or res.generation != scope.generation:
                raise Refused("binding")
            run_found = rows.get(run_row(res.run_id or ""))
            if run_found is None:
                raise Refused("no_run")
            self._check_run(run_found, scope, month, now)
            ops.append(Touch(run_found.key, run_found.etag))
        elif res.run_id is not None or res.purpose != scope.purpose:
            raise Refused("binding")
        sent = replace(res, state=ResState.SENT, dispatch_token_hash=token_hash)
        ops.insert(0, Replace(found.key, sent.to_doc(), found.etag))
        ops.insert(1, Touch(month_row(res.month), rows[month_row(res.month)].etag))
        return ops

    # --- outcomes ---------------------------------------------------------------------

    async def settle(
        self, res_id: str, usage: Usage, *, request_id: str | None, live: bool
    ) -> None:
        """Record the provider's usage in full: never refused for a cap.

        ``UNKNOWN → SETTLED`` only for a genuine late response in the same live
        invocation (``live``). An earlier generation's outcome moves no counter, except
        a proven excess over its maximum, recorded once as ``late_excess``.

        Args:
            res_id (str): The reservation.
            usage (Usage): Provider-reported usage.
            request_id (str | None): The provider's request id, if valid.
            live (bool): Whether this process sent the attempt.

        Raises:
            Refused: If the reservation can't be settled (never sent, or not live).
            LedgerUnavailableError: If the store can't be reached.
        """
        for _ in range(RETRIES):
            try:
                ops = await self._outcome_ops(res_id, usage, request_id=request_id, live=live)
                if ops:
                    await self.store.transact(ops)
                return
            except LedgerConflictError:
                continue
            except LedgerUnavailableError:
                found = await self._reservation_doc(res_id)
                if found is not None and found.state is ResState.SETTLED:
                    return
                raise
        raise LedgerUnavailableError

    async def unknown(self, res_id: str, *, request_id: str | None = None) -> None:
        """Hold a sent attempt at its maximum: its outcome isn't known.

        Args:
            res_id (str): The reservation.
            request_id (str | None): The provider's request id, if a reply had one.

        Raises:
            LedgerUnavailableError: If the store can't be reached.
        """
        for _ in range(RETRIES):
            try:
                ops = await self._outcome_ops(res_id, None, request_id=request_id, live=False)
                if ops:
                    await self.store.transact(ops)
                return
            except LedgerConflictError:
                continue
        raise LedgerUnavailableError

    async def release(self, res_id: str) -> None:
        """Release a never-sent reservation (reconciler and run close only)."""
        for _ in range(RETRIES):
            try:
                ops = await self._release_ops(res_id)
                if ops:
                    await self.store.transact(ops)
                return
            except LedgerConflictError:
                continue
        raise LedgerUnavailableError

    async def _rows_for(self, res: Reservation) -> dict[str, Versioned]:
        keys = [month_row(res.month)]
        if res.run_id:
            keys.append(run_row(res.run_id))
        if res.service:
            keys.append(quota_row(res.service, res.month))
        return await self.store.get(keys)

    async def _outcome_ops(
        self, res_id: str, usage: Usage | None, *, request_id: str | None, live: bool
    ) -> list[Op]:
        found = (await self.store.get([res_row(res_id)])).get(res_row(res_id))
        if found is None:
            raise Refused("no_reservation")
        res = Reservation.from_doc(found.doc)
        settling = usage is not None
        if res.state is ResState.SETTLED or (not settling and res.state is ResState.UNKNOWN):
            return []
        if res.state is ResState.UNKNOWN and not live:
            raise Refused("not_live")
        if res.state not in (ResState.SENT, ResState.UNKNOWN):
            raise Refused("state")
        rows = await self._rows_for(res)
        if month_row(res.month) not in rows:
            raise LedgerUnavailableError
        month = Month.from_doc(rows[month_row(res.month)].doc)
        run_found = rows.get(run_row(res.run_id)) if res.run_id else None
        run = Run.from_doc(run_found.doc) if run_found else None
        quota_found = rows.get(quota_row(res.service, res.month)) if res.service else None
        quota = Quota.from_doc(quota_found.doc) if quota_found else None
        dev = month.counters(res.allocation)
        was_sent = res.state is ResState.SENT
        res.request_id = res.request_id or valid_request_id(request_id)
        overrun = False
        if usage is None:
            res.state = ResState.UNKNOWN
        else:
            actual = actual_cost(AiOperation(res.operation), usage, res.price_version)
            res.state, res.actual_cost = ResState.SETTLED, actual
            if isinstance(usage, TokenUsage):
                res.prompt_tokens = usage.prompt_tokens
                res.completion_tokens = usage.completion_tokens
                overrun = usage.prompt_tokens > res.counted_units
            elif isinstance(usage, TextRecords) and usage.records > res.quota_units:
                overrun = True
            overrun = overrun or actual > res.max_cost
        records = usage.records if isinstance(usage, TextRecords) else res.quota_units
        if res.generation == month.generation:
            self._move(res, usage, dev, run, was_sent=was_sent)
            if quota is not None and was_sent:
                quota.reserved -= res.quota_units
                quota.used += max(records, res.quota_units)
            over_run = run is not None and run.unknown + run.settled + run.open > run.budget
            overrun = overrun or over_run or month.over_cap()
        else:
            if run is not None and run.generation == res.generation:
                # The run belongs to the earlier generation too: its own counters still
                # move, so it can close; the month's are inside the write-off.
                self._move(res, usage, Counters(), run, was_sent=was_sent)
            excess = (res.actual_cost or 0) - res.max_cost
            if usage is not None and excess > 0 and not res.excess_recorded:
                # An earlier generation's maximum is inside the write-off; only excess counts.
                dev.late_excess += excess
                res.excess_recorded = True
            else:
                overrun = False
        if overrun:
            month.disable_for_overrun(res.price_version)
        ops: list[Op] = [
            Replace(found.key, res.to_doc(), found.etag),
            Replace(month_row(res.month), month.to_doc(), rows[month_row(res.month)].etag),
        ]
        if run is not None and run_found is not None:
            ops.append(Replace(run_found.key, run.to_doc(), run_found.etag))
        if quota is not None and quota_found is not None:
            ops.append(Replace(quota_found.key, quota.to_doc(), quota_found.etag))
        return ops

    @staticmethod
    def _move(
        res: Reservation, usage: Usage | None, dev: Any, run: Run | None, *, was_sent: bool
    ) -> None:
        """Move counters for one same-generation outcome, exactly once."""
        actual = res.actual_cost or 0
        if run is not None and run.state is not RunState.CLOSED:
            if was_sent:
                run.open -= res.max_cost
            else:
                run.unknown -= res.max_cost
            if usage is None:
                run.unknown += res.max_cost
            else:
                run.settled += actual
            return
        if run is not None:  # closed: its unknown children were transferred to the month
            dev.unknown -= res.max_cost
            dev.settled += actual
            return
        if was_sent:
            dev.direct_open -= res.max_cost
        else:
            dev.unknown -= res.max_cost
        if usage is None:
            dev.unknown += res.max_cost
        else:
            dev.settled += actual

    async def _release_ops(self, res_id: str) -> list[Op]:
        found = (await self.store.get([res_row(res_id)])).get(res_row(res_id))
        if found is None:
            raise Refused("no_reservation")
        res = Reservation.from_doc(found.doc)
        if res.state is not ResState.RESERVED:
            return []
        rows = await self._rows_for(res)
        res.state = ResState.RELEASED
        ops: list[Op] = [Replace(found.key, res.to_doc(), found.etag)]
        month_found = rows.get(month_row(res.month))
        if month_found is None:
            return ops
        month = Month.from_doc(month_found.doc)
        run_found = rows.get(run_row(res.run_id)) if res.run_id else None
        if res.generation != month.generation:
            if run_found is not None:
                run = Run.from_doc(run_found.doc)
                if run.generation == res.generation and run.state is not RunState.CLOSED:
                    run.open -= res.max_cost
                    ops.append(Replace(run_found.key, run.to_doc(), run_found.etag))
            return ops
        if run_found is not None:
            run = Run.from_doc(run_found.doc)
            if run.state is not RunState.CLOSED:
                run.open -= res.max_cost
                ops.append(Replace(run_found.key, run.to_doc(), run_found.etag))
        elif res.run_id is None:
            month.counters(res.allocation).direct_open -= res.max_cost
        if res.service:
            quota_found = rows.get(quota_row(res.service, res.month))
            if quota_found is not None:
                quota = Quota.from_doc(quota_found.doc)
                quota.reserved -= res.quota_units
                ops.append(Replace(quota_found.key, quota.to_doc(), quota_found.etag))
            if res.day == month.day:  # an earlier day's units are never returned
                month.day_f0[res.service] = month.day_f0.get(res.service, 0) - res.quota_units
        ops.append(Replace(month_found.key, month.to_doc(), month_found.etag))
        return ops

    async def record_operation(self, res_id: str, location: str) -> None:
        """Store a long-running operation's location for polling after a crash (L14)."""
        for _ in range(RETRIES):
            found = (await self.store.get([res_row(res_id)])).get(res_row(res_id))
            if found is None:
                raise Refused("no_reservation")
            res = Reservation.from_doc(found.doc)
            if res.state is not ResState.SENT:
                raise Refused("state")
            res.operation_location = location
            try:
                await self.store.transact([Replace(found.key, res.to_doc(), found.etag)])
                return
            except LedgerConflictError:
                continue
        raise LedgerUnavailableError

    async def operation_location(self, res_id: str) -> str | None:
        """The stored location to poll; a re-submit needs a new reservation (L14)."""
        res = await self._reservation_doc(res_id)
        return res.operation_location if res else None


@dataclass
class _Live:
    holder: _Holder
    fingerprint: str
    attempted: bool = False
    sent: bool = False


class LedgerGate:
    """SPA-22's :class:`spa.app.ai.SpendGate` over the durable ledger."""

    def __init__(self, ledger: Ledger) -> None:
        """Wire the gate.

        Args:
            ledger (Ledger): The ledger for this process's identity.
        """
        self._ledger = ledger
        self._live: dict[str, _Live] = {}

    async def reserve(self, attempt: Attempt) -> Ticket:
        """Reserve under the current scope, or raise :class:`GateRefusedError`."""
        holder = _SCOPE.get()
        if holder is None or holder.closed:
            raise GateRefusedError(RefusalReason.SPEND_REFUSED)
        try:
            res_id = await self._ledger.reserve(attempt)
        except Refused as refusal:
            reason = RefusalReason.QUOTA_EXHAUSTED if refusal.quota else RefusalReason.SPEND_REFUSED
            raise GateRefusedError(reason) from None
        except LedgerUnavailableError:
            raise GateRefusedError(RefusalReason.SPEND_REFUSED) from None
        self._live[res_id] = _Live(holder, hashlib.sha256(attempt.body).hexdigest())
        return Ticket(res_id)

    async def mark_sent(self, ticket: Ticket) -> bool:
        """Renew the live lease, then dispatch; True at most once per reservation."""
        live = self._live.get(ticket.value)
        if live is None or live.attempted or live.holder.closed:
            return False
        live.attempted = True  # one shot, whatever happens next
        scope = live.holder.scope
        if isinstance(scope, RunScope):
            try:
                await scope.renew()
            except Exception:
                return False
        nonce = secrets.token_bytes(32)
        confirmed = await self._ledger.dispatch(
            ticket.value, scope, live.fingerprint, hashlib.sha256(nonce).hexdigest()
        )
        live.sent = confirmed
        return confirmed

    async def settle(self, ticket: Ticket, usage: Usage, *, request_id: str | None = None) -> None:
        """Record the usage in full."""
        live = self._live.get(ticket.value)
        await self._ledger.settle(
            ticket.value, usage, request_id=request_id, live=live is not None and live.sent
        )

    async def unknown(self, ticket: Ticket, *, request_id: str | None = None) -> None:
        """Hold the attempt at its maximum."""
        await self._ledger.unknown(ticket.value, request_id=request_id)

    async def record_operation(self, ticket: Ticket, location: str) -> None:
        """Store a long-running operation's location (L14)."""
        await self._ledger.record_operation(ticket.value, location)
