"""The spend ledger's pure rules (contract 11): entities, admission, outcomes and time.

Amounts are integer micro-USD, always rounded up. Admission (reserve, claim, dispatch)
checks every cap; outcomes (settle, unknown, release, close, write-off) never refuse and
instead disable the month when a counter ends above its cap.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import ROUND_CEILING, Decimal
from enum import StrEnum
from typing import Any, Final
from uuid import UUID, uuid5

RUN_NAMESPACE: Final = UUID("6f1e2a4c-39a0-5d1b-9c7e-5d39a1edc0de")
"""UUIDv5 namespace for run identities; fixed forever."""
BLACKOUT: Final = timedelta(minutes=10)
"""No attempt is dispatched in the last ten minutes of a UTC month."""
MAX_RUN_CALLS: Final = 8
"""C4: model calls per run."""
RUN_WALL_CLOCK: Final = timedelta(seconds=90)
"""C4: no new dispatch after this from a run's start."""
CLEANUP_GRACE: Final = timedelta(seconds=60 + 30)
"""After the dispatch cutoff: the longest attempt (60 s) plus a margin, for settle and close."""
CLAIM_WINDOW: Final = timedelta(minutes=15)
"""A claim not started by then is closed by the reconciler."""
PRICE_ORDER: Final = ("v1", "v2")
"""Published price versions, oldest first: the app's append-only table in order (a test
keeps them equal). A month's version only ever moves forward along it."""


def price_rank(version: str) -> int:
    """A published price version's place in :data:`PRICE_ORDER`.

    Raises:
        KeyError: For a blank or unknown version, which is never ranked.
    """
    if version not in PRICE_ORDER:
        raise KeyError(version)
    return PRICE_ORDER.index(version)


def highest_price(*versions: str | None) -> str | None:
    """The highest of the given overrun or price versions, ignoring None and blanks.

    An unknown version counts as the highest, so it is never dropped and can't be
    cleared by a known one: anything that needs its rank refuses instead.
    """

    def order(version: str) -> int:
        return PRICE_ORDER.index(version) if version in PRICE_ORDER else len(PRICE_ORDER)

    return max((v for v in versions if v), key=order, default=None)


class BudgetError(ValueError):
    """A budget or top-up file breaks a frozen rule."""


class Allocation(StrEnum):
    """Month allocations. Only ``dev`` is active until its owning items (CR-1)."""

    DEV = "dev"
    EVAL = "eval"
    EVAL_PARTIAL = "eval_partial"
    DI_S0 = "di_s0"


INACTIVE: Final = frozenset({Allocation.EVAL, Allocation.EVAL_PARTIAL, Allocation.DI_S0})


class MonthState(StrEnum):
    """A month row's lifecycle."""

    PENDING_OPEN = "PENDING_OPEN"
    OPEN = "OPEN"
    CLOSED = "CLOSED"


class ResState(StrEnum):
    """A reservation's lifecycle."""

    RESERVED = "RESERVED"
    SENT = "SENT"
    SETTLED = "SETTLED"
    UNKNOWN = "UNKNOWN"
    RELEASED = "RELEASED"
    ARCHIVED_LIABILITY = "ARCHIVED_LIABILITY"


class RunState(StrEnum):
    """A development run's lifecycle."""

    CLAIMED = "CLAIMED"
    RUNNING = "RUNNING"
    CLOSING = "CLOSING"
    CLOSED = "CLOSED"


RES_NEXT: Final[Mapping[ResState, frozenset[ResState]]] = {
    ResState.RESERVED: frozenset({ResState.SENT, ResState.RELEASED}),
    ResState.SENT: frozenset({ResState.SETTLED, ResState.UNKNOWN}),
    ResState.UNKNOWN: frozenset({ResState.SETTLED, ResState.ARCHIVED_LIABILITY}),
    ResState.SETTLED: frozenset(),
    ResState.RELEASED: frozenset(),
    ResState.ARCHIVED_LIABILITY: frozenset(),
}
RUN_NEXT: Final[Mapping[RunState, frozenset[RunState]]] = {
    RunState.CLAIMED: frozenset({RunState.RUNNING, RunState.CLOSING}),
    RunState.RUNNING: frozenset({RunState.CLOSING}),
    RunState.CLOSING: frozenset({RunState.CLOSED}),
    RunState.CLOSED: frozenset(),
}
MONTH_NEXT: Final[Mapping[MonthState, frozenset[MonthState]]] = {
    MonthState.PENDING_OPEN: frozenset({MonthState.OPEN}),
    MonthState.OPEN: frozenset({MonthState.CLOSED}),
    MonthState.CLOSED: frozenset(),
}


def _closure[S: StrEnum](graph: Mapping[S, frozenset[S]], start: S, end: S) -> bool:
    seen, stack = {start}, [start]
    while stack:
        for following in graph[stack.pop()]:
            if following not in seen:
                seen.add(following)
                stack.append(following)
    return end in seen


def reachable(start: ResState, end: ResState) -> bool:
    """Whether a reservation can legally move from ``start`` to ``end`` (or stay)."""
    return _closure(RES_NEXT, start, end)


def run_reachable(start: RunState, end: RunState) -> bool:
    """Whether a run can legally move from ``start`` to ``end`` (or stay)."""
    return _closure(RUN_NEXT, start, end)


def month_reachable(start: MonthState, end: MonthState) -> bool:
    """Whether a month row can legally move from ``start`` to ``end`` (or stay)."""
    return _closure(MONTH_NEXT, start, end)


def to_micro(amount: Decimal) -> int:
    """Micro-USD from a Decimal number of micro-USD, rounded up.

    Args:
        amount (Decimal): Micro-USD, possibly fractional.

    Returns:
        int: The ceiling.
    """
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def month_key(now: datetime) -> str:
    """The UTC month, ``YYYY-MM``."""
    return now.astimezone(UTC).strftime("%Y-%m")


def next_month_key(key: str) -> str:
    """The month after ``key``."""
    year, month = (int(part) for part in key.split("-"))
    return f"{year + month // 12:04d}-{month % 12 + 1:02d}"


def utc_day(now: datetime) -> str:
    """The UTC day, ``YYYY-MM-DD``."""
    return now.astimezone(UTC).strftime("%Y-%m-%d")


def month_end(key: str) -> datetime:
    """The first instant after the month ``key``."""
    year, month = (int(part) for part in next_month_key(key).split("-"))
    return datetime(year, month, 1, tzinfo=UTC)


def in_blackout(now: datetime) -> bool:
    """Whether ``now`` is in the last ten minutes of its UTC month."""
    return month_end(month_key(now)) - now.astimezone(UTC) <= BLACKOUT


def run_id(tenant_id: UUID, investigation_id: UUID, run_no: int, attempt: int) -> UUID:
    """The tenant-qualified, deterministic identity of one run attempt.

    Args:
        tenant_id (UUID): Owning tenant.
        investigation_id (UUID): The investigation.
        run_no (int): Which request of that investigation.
        attempt (int): Which retry of that request.

    Returns:
        UUID: The same for every delivery of the same attempt.
    """
    return uuid5(RUN_NAMESPACE, f"{tenant_id}:{investigation_id}:{run_no}:{attempt}")


def validate_caps(caps: Mapping[str, int], *, cap_total: int) -> None:
    """Refuse a budget that funds an inactive allocation or has no development money.

    Args:
        caps (Mapping[str, int]): Allocation caps in micro-USD.
        cap_total (int): The month total.

    Raises:
        BudgetError: If a cap is negative or unknown, an inactive allocation has money
            (CR-1), or the development or total cap isn't positive.
    """
    for name, cap in caps.items():
        try:
            allocation = Allocation(name)
        except ValueError:
            raise BudgetError(f"unknown allocation {name}") from None
        if cap < 0:
            raise BudgetError(f"negative cap for {name}")
        if allocation in INACTIVE and cap != 0:
            raise BudgetError(f"inactive allocation {name} must have cap 0 (CR-1)")
    if caps.get(Allocation.DEV.value, 0) <= 0 or cap_total <= 0:
        raise BudgetError("the dev and total caps must be positive")


@dataclass
class Counters:
    """One allocation's cap and conserved counters (micro-USD)."""

    cap: int = 0
    direct_open: int = 0
    unknown: int = 0
    settled: int = 0
    encumbered: int = 0
    written_off: int = 0
    late_excess: int = 0

    def used(self) -> int:
        """Everything that counts against the cap."""
        return (
            self.direct_open
            + self.unknown
            + self.settled
            + self.encumbered
            + self.written_off
            + self.late_excess
        )


@dataclass
class Month:
    """The month row: caps, counters, switches and the current UTC day's counts."""

    key: str
    state: MonthState = MonthState.PENDING_OPEN
    enabled: bool = False
    disabled_reason: str | None = None
    generation: int = 0
    price_version: str = ""
    cap_total: int = 0
    alloc: dict[Allocation, Counters] = field(default_factory=dict)
    direct_purposes: dict[str, int] = field(default_factory=dict)
    day: str = ""
    day_agent_runs: int = 0
    day_agent_max: int = 0
    day_f0: dict[str, int] = field(default_factory=dict)
    day_f0_max: dict[str, int] = field(default_factory=dict)
    changed_at: str = ""
    overrun_price_version: str | None = None
    switch_seq: int = 0
    """Bumped by every owner switch (open, enable, disable, write-off); each switch's
    audit entity records it, so the comparison can check who last turned spending on."""
    mismatch_seq: int = 0
    """The switch that stopped the month for a snapshot mismatch, until enable clears it:
    only a snapshot holding that switch or a later one proves the mismatch resolved."""

    @classmethod
    def empty(cls, key: str) -> Month:
        """A disabled placeholder with every allocation at zero."""
        return cls(key=key, alloc={allocation: Counters() for allocation in Allocation})

    def counters(self, allocation: Allocation) -> Counters:
        """The allocation's counters (created at zero if absent)."""
        return self.alloc.setdefault(allocation, Counters())

    def total_used(self) -> int:
        """Everything counted against the month total."""
        return sum(counters.used() for counters in self.alloc.values())

    def over_cap(self) -> bool:
        """Whether any counter ends above its cap (an outcome may do this)."""
        return self.total_used() > self.cap_total or any(
            counters.used() > counters.cap for counters in self.alloc.values()
        )

    def roll_day(self, day: str) -> None:
        """Start a new UTC day's counts; earlier days are never returned to."""
        if day > self.day:
            self.day, self.day_agent_runs, self.day_f0 = day, 0, {}

    def disable_for_overrun(self, price_version: str) -> bool:
        """Stop spending: an estimator or cap was exceeded (L10, L27).

        Returns:
            bool: Whether the stop changed; a change is a switch the caller audits.
        """
        # Only ever upward: a late overrun at an older version never replaces a newer one.
        stop = (False, "overrun", highest_price(self.overrun_price_version, price_version))
        if (self.enabled, self.disabled_reason, self.overrun_price_version) == stop:
            return False
        self.enabled, self.disabled_reason, self.overrun_price_version = stop
        self.switch_seq += 1
        return True

    def disable_for_mismatch(self) -> bool:
        """Stop spending: a response named another model than the one priced.

        A month already off keeps its reason, so an owner or overrun stop isn't relabelled.

        Returns:
            bool: Whether the stop changed; a change is a switch the caller audits.
        """
        if not self.enabled:
            return False
        self.enabled, self.disabled_reason = False, "model_mismatch"
        self.switch_seq += 1
        return True

    def enable_problem(self) -> str | None:
        """Why the month can't be enabled on headroom grounds, or None (R161-01).

        Only the total and ``dev`` need positive headroom; inactive allocations stay
        at cap 0 with zero use and are refused at admission anyway.
        """
        if self.cap_total - self.total_used() <= 0:
            return "total_exhausted"
        dev = self.counters(Allocation.DEV)
        if dev.cap - dev.used() <= 0:
            return "dev_exhausted"
        if any(self.counters(a).cap or self.counters(a).used() for a in INACTIVE):
            return "inactive_funded"
        return None

    def to_doc(self) -> dict[str, Any]:
        """A JSON-ready document."""
        doc = asdict(self)
        doc["alloc"] = {a.value: asdict(c) for a, c in self.alloc.items()}
        return doc

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Month:
        """Rebuild from :meth:`to_doc`."""
        data = dict(doc)
        data["state"] = MonthState(data["state"])
        data["alloc"] = {Allocation(a): Counters(**c) for a, c in data["alloc"].items()}
        return cls(**data)


def month_limits(month: Month) -> dict[str, Any]:
    """The limits a month row must keep between owner changes (R160/R161 detection)."""
    return {
        "caps": {a.value: c.cap for a, c in sorted(month.alloc.items())},
        "cap_total": month.cap_total,
        "direct_purposes": dict(sorted(month.direct_purposes.items())),
        "day_agent_max": month.day_agent_max,
        "day_f0_max": dict(sorted(month.day_f0_max.items())),
    }


def quota_limits(quota: Quota) -> dict[str, Any]:
    """The limits a quota row must keep between owner changes, and how it was built."""
    return {
        "soft_cap": quota.soft_cap,
        "pre_reserved": dict(quota.pre_reserved),
        "written_off": quota.written_off,
        "generation": quota.generation,
    }


def admission_problem(
    month: Month,
    run: Run | None,
    quota: Quota | None,
    service: str | None,
    *,
    allocation: Allocation = Allocation.DEV,
) -> str | None:
    """Why an admission (already applied to these copies) breaks a cap, or None.

    Args:
        month (Month): The month after the admission's changes.
        run (Run | None): The run after them, for run-scoped calls.
        quota (Quota | None): The F0 quota row after them, for safety calls.
        service (str | None): The F0 service, for the day's record count.
        allocation (Allocation): The allocation charged.

    Returns:
        str | None: The first broken rule.
    """
    if allocation in INACTIVE:
        return "inactive"
    counters = month.counters(allocation)
    if counters.used() > counters.cap:
        return "allocation"
    if month.total_used() > month.cap_total:
        return "total"
    if run is not None:
        if run.open + run.unknown + run.settled > run.budget:
            return "run_budget"
        if run.calls > MAX_RUN_CALLS:
            return "run_calls"
    if month.day_agent_runs > month.day_agent_max:
        return "day_runs"
    if service is not None:
        if month.day_f0.get(service, 0) > month.day_f0_max.get(service, 0):
            return "day_records"
        if quota is None or quota.reserved + quota.used + quota.pre_reserved_other() > (
            quota.soft_cap
        ):
            return "quota"
    return None


def quota_generation_problem(quota: Quota, month: Month) -> str | None:
    """Why a quota row's generation isn't supported by its month, or None.

    A row kept through a write-off may be older than its month; a row rebuilt by a
    write-off carries that write-off's generation and counts its records as used. A
    generation ahead of the month, or a rebuilt row using less than the write-off
    counted, is no rebuild; the owner may still raise its cap afterwards.
    """
    if quota.generation > month.generation:
        return "quota_generation"
    if quota.generation > 0 and quota.used < quota.written_off:
        return "quota_generation"
    return None


def quota_tracks(quota: Quota, res_generation: int, month: Month | None) -> bool:
    """Whether a reservation's records move this quota row.

    Only a valid rebuild stops tracking older reservations; an unsupported generation
    never hides usage (with the month row missing, the generation is taken as written).
    """
    valid = month is None or quota_generation_problem(quota, month) is None
    return res_generation >= quota.generation or not valid


@dataclass
class Reservation:
    """One attempt's reservation (``res:<id>``)."""

    id: str
    month: str
    generation: int
    price_version: str
    allocation: Allocation
    purpose: str
    operation: str
    caller: str
    fingerprint: str
    counted_units: int
    quota_units: int
    service: str | None
    max_cost: int
    deadline: str
    day: str
    state: ResState = ResState.RESERVED
    tenant: str | None = None
    run_id: str | None = None
    outbox_id: str | None = None
    lease_gen: int | None = None
    dispatch_token_hash: str | None = None
    request_id: str | None = None
    prompt_tokens: int | None = None
    completion_tokens: int | None = None
    actual_cost: int | None = None
    operation_location: str | None = None
    excess_recorded: bool = False
    excess_generation: int | None = None
    """The month generation that recorded the excess; a later write-off folds it once."""
    records: int | None = None
    """F0 text records the provider reported at settlement."""

    def to_doc(self) -> dict[str, Any]:
        """A JSON-ready document."""
        return asdict(self)

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Reservation:
        """Rebuild from :meth:`to_doc`."""
        data = dict(doc)
        data["allocation"] = Allocation(data["allocation"])
        data["state"] = ResState(data["state"])
        return cls(**data)


@dataclass
class Run:
    """One development run's encumbrance (``devrun:<run_id>``)."""

    id: str
    tenant: str
    investigation: str
    run_no: int
    attempt: int
    outbox_id: str
    lease_gen: int
    budget: int
    claim_deadline: str
    state: RunState = RunState.CLAIMED
    open: int = 0
    unknown: int = 0
    settled: int = 0
    calls: int = 0
    dispatch_deadline: str | None = None
    cleanup_deadline: str | None = None
    outcome: str | None = None
    reason: str | None = None
    month: str = ""
    generation: int = 0
    transferred: bool = False
    day: str = ""
    """The UTC day whose run count the claim debited."""

    @classmethod
    def claimed(
        cls,
        tenant: UUID,
        investigation: UUID,
        run_no: int,
        attempt: int,
        outbox_id: UUID,
        lease_gen: int,
        *,
        budget: int,
        now: datetime,
        month: str = "",
        generation: int = 0,
    ) -> Run:
        """A new claim bound to the delivery that made it."""
        return cls(
            id=str(run_id(tenant, investigation, run_no, attempt)),
            tenant=str(tenant),
            investigation=str(investigation),
            run_no=run_no,
            attempt=attempt,
            outbox_id=str(outbox_id),
            lease_gen=lease_gen,
            budget=budget,
            claim_deadline=(now + CLAIM_WINDOW).isoformat(),
            month=month,
            generation=generation,
            day=utc_day(now),
        )

    def to_doc(self) -> dict[str, Any]:
        """A JSON-ready document."""
        return asdict(self)

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Run:
        """Rebuild from :meth:`to_doc`."""
        data = dict(doc)
        data["state"] = RunState(data["state"])
        return cls(**data)


@dataclass
class Quota:
    """One F0 service's monthly records (``quota:<service>:<YYYY-MM>``)."""

    service: str
    month: str
    soft_cap: int
    pre_reserved: dict[str, int] = field(default_factory=dict)
    reserved: int = 0
    used: int = 0
    generation: int = 0
    """The month generation that built this row; it tracks reservations from then on."""
    written_off: int = 0
    """The records the write-off that rebuilt this row counted as used."""

    def pre_reserved_other(self, allocation: Allocation = Allocation.DEV) -> int:
        """Records held back for allocations other than the caller's (Q1)."""
        return sum(n for a, n in self.pre_reserved.items() if a != allocation.value)

    def to_doc(self) -> dict[str, Any]:
        """A JSON-ready document."""
        return asdict(self)

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Quota:
        """Rebuild from :meth:`to_doc`."""
        data = dict(doc)
        if "written_off" not in data and int(data.get("generation", 0)) > 0:
            data["written_off"] = data["soft_cap"]  # rebuilt before the field existed
        return cls(**data)


@dataclass
class Marker:
    """A committed budget file applied to a month (``budgetfile:<YYYY-MM>:<n>``).

    ``n`` = 0 is the opening file; later numbers are top-ups after write-offs.
    """

    month: str
    n: int
    blob: str
    predecessor: str | None
    generation: int
    caps: dict[str, int]
    cap_total: int
    covered_liability: int = 0
    snapshot_id: str | None = None
    applied_at: str = ""
    limits: dict[str, Any] = field(default_factory=dict)
    """The month's limits after this file applied; the comparison checks the row."""

    def to_doc(self) -> dict[str, Any]:
        """A JSON-ready document."""
        return asdict(self)

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> Marker:
        """Rebuild from :meth:`to_doc`."""
        return cls(**dict(doc))


@dataclass(frozen=True)
class LimitsRecord:
    """An owner change to an open month's limits (``limits:<YYYY-MM>:<seq>``).

    Within a generation the latest record, not the budget file's marker, holds the limits
    the month row must keep. A write-off carries the latest one its snapshot proves into
    the new generation's marker.
    """

    month: str
    generation: int
    seq: int
    limits: dict[str, Any]
    applied_at: str = ""

    def to_doc(self) -> dict[str, Any]:
        """A JSON-ready document."""
        return asdict(self)

    @classmethod
    def from_doc(cls, doc: Mapping[str, Any]) -> LimitsRecord:
        """Rebuild from :meth:`to_doc`."""
        return cls(**dict(doc))


def limits_row(month: str, seq: int) -> str:
    """A limits record's key, ordered by its sequence."""
    return f"limits:{month}:{seq:06d}"
