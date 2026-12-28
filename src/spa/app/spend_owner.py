"""Owner control of the ledger, loss handling and snapshots (§6.6, §14.2, R161, R162).

A month opens disabled from a reviewed budget file and is enabled only on a fresh
healthy snapshot that includes it. A loss is never a fresh allowance: the month stops,
an authorized write-off charges the cumulative approved allowance (or more, if more is
known) under a new generation, and a reviewed top-up adds headroom. Snapshots are
append-only; a failed comparison publishes non-OK health and never becomes a baseline.
"""

import contextlib
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from spa.app.ai import AiOperation, Attempt
from spa.app.ledger_store import (
    Health,
    HealthConflictError,
    Insert,
    LedgerConflictError,
    LedgerExistsError,
    LedgerStore,
    LedgerUnavailableError,
    Op,
    Replace,
    Snapshot,
    SnapshotExistsError,
    SnapshotStore,
    Versioned,
)
from spa.app.prices import PRICE_VERSION, PRICES
from spa.app.spend import (
    SELFTEST_PURPOSE,
    DirectScope,
    Ledger,
    Refused,
    audit_insert,
    month_row,
    quota_row,
    spend_scope,
)
from spa.app.spend_runs import Runs
from spa.domain.ledger import (
    INACTIVE,
    Allocation,
    BudgetError,
    Counters,
    LimitsRecord,
    Marker,
    Month,
    MonthState,
    Quota,
    Reservation,
    ResState,
    Run,
    RunState,
    highest_price,
    limits_row,
    month_end,
    month_key,
    month_limits,
    next_month_key,
    price_rank,
    quota_limits,
    utc_day,
    validate_caps,
)
from spa.domain.ledger_compare import (
    Comparison,
    compare,
    day_use,
    liability,
    overran,
    proven_limits,
    quota_consistent,
    snapshot_liability,
)

SCAN_ATTEMPTS: Final = 3
"""A scan during which a month row changed is repeated this many times."""


class NotOwnerError(PermissionError):
    """An owner command was run by another identity."""


def micro_usd(value: object, name: str) -> int:
    """A USD amount as whole micro-USD, from a budget file or the command line."""
    try:
        amount = Decimal(str(value))
    except InvalidOperation:
        raise BudgetError(f"{name} is not a number") from None
    if amount < 0 or amount * 1_000_000 != (amount * 1_000_000).to_integral_value():
        raise BudgetError(f"{name} must be a non-negative whole number of micro-USD")
    return int(amount * 1_000_000)


@dataclass(frozen=True)
class F0Budget:
    """One F0 service's month: records, the day's maximum and pre-reservations."""

    records_per_month: int
    records_per_day: int
    pre_reserved: Mapping[str, int] = field(default_factory=dict)


@dataclass(frozen=True)
class LimitChange:
    """New values for some of an open month's limits; anything left out keeps its value.

    Money is in micro-USD, records and runs are counts.
    """

    runs_per_day: int | None = None
    cap_total: int | None = None
    caps: Mapping[str, int] = field(default_factory=dict)
    direct_purposes: Mapping[str, int] = field(default_factory=dict)
    f0_per_day: Mapping[str, int] = field(default_factory=dict)
    f0_per_month: Mapping[str, int] = field(default_factory=dict)

    def check(self) -> None:
        """Refuse a change that is empty or out of range before anything is read.

        Raises:
            BudgetError: With what is wrong.
        """
        maps = (self.caps, self.direct_purposes, self.f0_per_day, self.f0_per_month)
        if self.runs_per_day is None and self.cap_total is None and not any(maps):
            raise BudgetError("nothing to change")
        if self.runs_per_day is not None and not 0 <= self.runs_per_day <= MAX_RUNS_PER_DAY:
            raise BudgetError(f"agent_runs_per_day must be 0..{MAX_RUNS_PER_DAY} (C4)")
        if any(v < 0 for m in maps for v in m.values()):
            raise BudgetError("a negative limit")


MAX_RUNS_PER_DAY: Final = 60
"""The most agent runs a day any budget file or limits change may allow."""


@dataclass(frozen=True)
class BudgetFile:
    """A reviewed ``ops/budget`` file, bound by its git blob hash.

    ``n`` is 0 for a month's opening file and 1, 2 … for top-ups after write-offs.
    """

    month: str
    n: int
    blob: str
    predecessor: str | None
    caps: Mapping[str, int]
    cap_total: int
    price_version: str = PRICE_VERSION
    direct_purposes: Mapping[str, int] = field(default_factory=dict)
    agent_runs_per_day: int = 0
    f0: Mapping[str, F0Budget] = field(default_factory=dict)


def parse_budget(data: Mapping[str, Any], *, blob: str) -> BudgetFile:
    """Validate a loaded YAML budget or top-up file.

    Args:
        data (Mapping[str, Any]): ``yaml.safe_load`` of the committed file.
        blob (str): Its git blob hash on ``origin/main``.

    Returns:
        BudgetFile: The validated file.

    Raises:
        BudgetError: On any malformed field, or a nonzero inactive cap (R161-01).
    """
    month = data.get("month")
    if not isinstance(month, str) or len(month) != 7:
        raise BudgetError("month must be YYYY-MM")
    allocations = data.get("allocations_usd")
    if not isinstance(allocations, Mapping):
        raise BudgetError("allocations_usd is required")
    caps = {str(k): micro_usd(v, f"allocations_usd.{k}") for k, v in allocations.items()}
    cap_total = micro_usd(data.get("cap_total_usd"), "cap_total_usd")
    n = data.get("topup", 0)
    if not isinstance(n, int) or n < 0:
        raise BudgetError("topup must be a non-negative integer")
    if n == 0:
        validate_caps(caps, cap_total=cap_total)
        # Any published version parses, so a write-off can re-read its chain; only
        # open_month insists on the current one.
        if data.get("price_version") not in PRICES:
            raise BudgetError("unknown price_version")
    else:
        for name, cap in caps.items():
            if Allocation(name) in INACTIVE and cap != 0:
                raise BudgetError(f"inactive allocation {name} must have cap 0 (CR-1)")
    predecessor = data.get("predecessor")
    if (n == 0) != (predecessor is None):
        raise BudgetError("a top-up names its predecessor; an opening file doesn't")
    purposes = data.get("direct_purposes_usd") or {}
    runs = data.get("agent_runs_per_day", 0)
    if not isinstance(runs, int) or not 0 <= runs <= MAX_RUNS_PER_DAY:
        raise BudgetError(f"agent_runs_per_day must be 0..{MAX_RUNS_PER_DAY} (C4)")
    f0: dict[str, F0Budget] = {}
    for service, spec in (data.get("f0") or {}).items():
        f0[str(service)] = F0Budget(
            int(spec["records_per_month"]),
            int(spec["records_per_day"]),
            {str(k): int(v) for k, v in (spec.get("pre_reserved") or {}).items()},
        )
    return BudgetFile(
        month=month,
        n=n,
        blob=blob,
        predecessor=str(predecessor) if predecessor is not None else None,
        caps=caps,
        cap_total=cap_total,
        price_version=str(data.get("price_version", PRICE_VERSION)),
        direct_purposes={
            str(k): micro_usd(v, f"direct_purposes_usd.{k}") for k, v in purposes.items()
        },
        agent_runs_per_day=runs,
        f0=f0,
    )


async def _scan_all(store: LedgerStore) -> tuple[dict[str, dict[str, Any]], dict[str, str]]:
    docs: dict[str, dict[str, Any]] = {}
    etags: dict[str, str] = {}
    async for versioned in store.scan(""):
        docs[versioned.key] = dict(versioned.doc)
        etags[versioned.key] = versioned.etag
    return docs, etags


async def stable_scan(store: LedgerStore) -> dict[str, dict[str, Any]] | None:
    """Every entity, from a scan during which no month row changed; None if unstable."""
    for _ in range(SCAN_ATTEMPTS):
        docs, etags = await _scan_all(store)
        months = [k for k in docs if k.startswith("month:")]
        after = await store.get(months)
        if all(after.get(k) and after[k].etag == etags[k] for k in months) and len(after) == len(
            months
        ):
            return docs
    return None


@dataclass(frozen=True)
class Verdict:
    """A comparison's outcome: ``OK``, ``UNCERTAIN`` or ``MISMATCH``."""

    status: str
    reasons: tuple[str, ...] = ()


def _compare(prev: Snapshot | None, docs: Mapping[str, Any]) -> Comparison:
    """A comparison that treats an unreadable entity as a mismatch, never a crash."""
    try:
        return compare(prev.entities if prev else None, prev.id if prev else None, docs)
    except (ValueError, KeyError, TypeError, AttributeError):
        return Comparison("MISMATCH", ("malformed",))


def snapshot_id(position: int) -> str:
    """A snapshot's id: its zero-padded position in the chain."""
    return f"{position:010d}"


def next_snapshot_id(prev_id: str | None) -> str:
    """The id after ``prev_id``; created only if absent, so the chain can't fork."""
    return snapshot_id(0 if prev_id is None else int(prev_id) + 1)


def history_problems(
    ids: list[str],
    latest: Snapshot | None,
    predecessor: Snapshot | None,
    health: Health | None,
    docs: Mapping[str, Mapping[str, Any]],
) -> tuple[str, ...]:
    """Why the snapshot history can't be trusted as the baseline, if it can't.

    The ids must run 0, 1, 2 … with no gap; the latest must name the one before it, and
    comparing that one with the latest must be OK. Lost history is told apart from a
    first open by the table itself: an enable, a write-off or any reservation or run
    means a snapshot existed, and every snapshot the table or health names must exist.
    """
    reasons: list[str] = []
    if ids != [snapshot_id(n) for n in range(len(ids))]:
        reasons.append("history:gap")
    if ids:
        before = ids[-2] if len(ids) > 1 else None
        if latest is None or (latest.id, latest.predecessor) != (ids[-1], before):
            reasons.append("history:link")
        elif before is not None:
            if predecessor is None or predecessor.id != before:
                reasons.append("history:link")
            elif _compare(predecessor, latest.entities).status != "OK":
                reasons.append("history:invalid")
    named = {i for i in (health.snapshot_id, health.tip) if i} if health else set()
    for key, doc in docs.items():
        if key.startswith("budgetfile:") and doc.get("snapshot_id"):
            named.add(str(doc["snapshot_id"]))
        if key.startswith("audit:") and doc.get("detail", {}).get("snapshot_id"):
            named.add(str(doc["detail"]["snapshot_id"]))
    existed = any(
        k.startswith(("res:", "devrun:"))
        or (k.startswith("audit:") and d.get("action") in ("enable", "write_off"))
        for k, d in docs.items()
    )
    if named - set(ids) or (existed and not ids):
        reasons.append("history:missing")
    if ids and (health is None or health.tip is None) and (existed or named):
        # The accepted chain's end is unknown although something relied on it. With no
        # enable, write-off, reservation or run yet, nothing could have been admitted
        # against health, so an interrupted first publication can safely be retried.
        reasons.append("history:tip")
    return tuple(reasons)


@dataclass(frozen=True)
class Checked:
    """A comparison's outcome and what it was made against.

    Attributes:
        verdict (Verdict): The outcome.
        docs (dict[str, Any] | None): The scanned entities, when stable.
        base (str | None): The snapshot compared against; a new snapshot must follow it.
        tip (str | None): The accepted chain's end from health, when readable.
    """

    verdict: Verdict
    docs: dict[str, Any] | None
    base: str | None = None
    tip: str | None = None


async def check(
    store: LedgerStore, snapshots: SnapshotStore
) -> tuple[Verdict, dict[str, Any] | None]:
    """Compare the table now with the latest good snapshot (two stable scans for MISMATCH).

    The baseline is trusted only when its history checks out (:func:`history_problems`).
    """
    checked = await check_against(store, snapshots)
    return checked.verdict, checked.docs


HEALTH_READS: Final = 3
"""A health read is retried this many times before a check gives up (transient I/O)."""


async def read_health(snapshots: SnapshotStore) -> tuple[Health | None, str | None]:
    """Health and its version, rereading a transient failure a bounded number of times.

    Raises:
        LedgerUnavailableError: If every read failed.
    """
    for attempt in range(HEALTH_READS):
        try:
            return await snapshots.health_version()
        except LedgerUnavailableError:
            if attempt == HEALTH_READS - 1:
                raise
    raise LedgerUnavailableError  # pragma: no cover - the loop always returns or raises


_UNREAD: Final = object()


async def check_against(
    store: LedgerStore, snapshots: SnapshotStore, *, health: Any = _UNREAD
) -> Checked:
    """:func:`check`, also returning the exact snapshot compared and the health tip.

    Args:
        store (LedgerStore): The table.
        snapshots (SnapshotStore): The snapshot container.
        health (Any): Health already read by the caller (so a publication can be bound
            to that read); read here when omitted.

    Returns:
        Checked: The verdict, the scan, the snapshot compared and the tip.
    """
    if health is _UNREAD:
        try:
            health, _ = await read_health(snapshots)
        except LedgerUnavailableError:
            return Checked(Verdict("UNCERTAIN", ("unreadable",)), None)
    tip = health.tip if health else None
    try:
        ids = await snapshots.ids()
        prev = await snapshots.get(ids[-1]) if ids else None
        before = await snapshots.get(ids[-2]) if len(ids) > 1 else None
        first = await stable_scan(store)
    except LedgerUnavailableError:
        return Checked(Verdict("UNCERTAIN", ("unreadable",)), None, tip=tip)
    base = prev.id if prev else None
    if first is None:
        return Checked(Verdict("UNCERTAIN", ("unstable",)), None, base, tip)
    if history := history_problems(ids, prev, before, health, first):
        return Checked(Verdict("MISMATCH", history), first, base, tip)
    result = _compare(prev, first)
    if result.status == "OK":
        return Checked(Verdict("OK"), first, base, tip)
    second = await stable_scan(store)
    if second is None:
        return Checked(Verdict("UNCERTAIN", ("unstable",)), None, base, tip)
    again = _compare(prev, second)
    if again.status == "OK":
        return Checked(Verdict("UNCERTAIN", ("changed",)), None, base, tip)
    return Checked(Verdict("MISMATCH", again.reasons), second, base, tip)


class Snapshotter:
    """The snapshot workflow (``gh-cost``): reads the table, writes snapshots and health."""

    def __init__(
        self,
        store: LedgerStore,
        snapshots: SnapshotStore,
        *,
        clock: Any = lambda: datetime.now(UTC),
    ) -> None:
        """Wire the snapshotter (read-only on the table)."""
        self._store = store
        self._snapshots = snapshots
        self._clock = clock

    async def run(self) -> Verdict:
        """Compare, append a snapshot only when OK, and publish health conditionally.

        Every publication is bound to the health version read before the comparison.
        An OK overtaken by a newer result publishes nothing and reports ``UNCERTAIN``,
        so a delayed OK never erases a newer stop or lowers the tip. A non-OK result
        is never lost to an OK: on a conflict it rereads and replaces that OK (keeping
        the furthest tip), and a newer non-OK stands. A failure that can't be published
        (health unreadable, or the race not settled within the bound) leaves a hold
        beside health instead of replacing a version it can't see, and admission stays
        refused until a later comparison publishes.
        """
        try:
            health, version = await read_health(self._snapshots)
            cleared = await self._snapshots.held()
        except LedgerUnavailableError:
            await self._hold()
            return Verdict("UNCERTAIN", ("health_unreadable",))
        tip = health.tip if health else None
        try:
            return await self._run(health, version, tip, cleared)
        except HealthConflictError:
            return Verdict("UNCERTAIN", ("concurrent",))
        except Exception:
            failed = Health("UNCERTAIN", self._clock().isoformat(), None, {}, tip, cleared)
            await self._publish_failure(failed, version)
            return Verdict("UNCERTAIN", ("failed",))

    async def _run(
        self, health: Health | None, version: str | None, tip: str | None, cleared: str | None
    ) -> Verdict:
        now = self._clock()
        checked = await check_against(self._store, self._snapshots, health=health)
        verdict, docs = checked.verdict, checked.docs
        generations = {
            d["key"]: int(d["generation"])
            for k, d in (docs or {}).items()
            if k.startswith("month:")
        }
        if verdict.status != "OK" or docs is None:
            # The tip survives a non-OK result: a lost snapshot stays lost on every rerun.
            result = Health(verdict.status, now.isoformat(), None, generations, tip, cleared)
            await self._publish_failure(result, version)
            return verdict
        # The successor of the exact snapshot compared; if another run extended the
        # chain meanwhile, this append collides instead of chaining an older scan.
        snapshot = Snapshot(next_snapshot_id(checked.base), now.isoformat(), checked.base, docs)
        try:
            await self._snapshots.append(snapshot)
        except SnapshotExistsError:
            # A concurrent run extended the chain first; its health stands.
            return Verdict("UNCERTAIN", ("concurrent",))
        new_tip = _furthest(tip, snapshot.id)  # never lowered
        ok = Health("OK", now.isoformat(), snapshot.id, generations, new_tip, cleared)
        await self._snapshots.publish_if(ok, version)
        return verdict

    async def _publish_failure(self, result: Health, version: str | None) -> None:
        """Publish a non-OK result that no OK can silently replace (bounded rereads)."""
        for _ in range(HEALTH_READS):
            try:
                await self._snapshots.publish_if(result, version)
                return
            except HealthConflictError:
                try:
                    current, version = await read_health(self._snapshots)
                except LedgerUnavailableError:
                    break
                if current is not None and current.status != "OK":
                    return  # a newer non-OK stands: admission is refused either way
                # An OK won the race: replace it, keeping the furthest tip it accepted.
                prior = current.tip if current else None
                result = replace(result, tip=_furthest(result.tip, prior))
            except Exception:  # unwritable: fall back to the hold, never raise from here
                break
        await self._hold()

    async def _hold(self) -> None:
        # If even the hold can't be written the container is unreachable, and the
        # gates refuse unreadable health anyway.
        with contextlib.suppress(Exception):
            await self._snapshots.hold()


def _furthest(*tips: str | None) -> str | None:
    """The furthest chain position among those known (ids are zero-padded)."""
    return max((t for t in tips if t is not None), default=None)


def _snapshot_overrun(key: str, docs: Mapping[str, Mapping[str, Any]]) -> str | None:
    """The highest price version of an overrun the snapshot already held, if any."""
    return highest_price(
        *(
            Reservation.from_doc(doc).price_version
            for doc_key, doc in docs.items()
            if doc_key.startswith("res:")
            and doc.get("month") == key
            and overran(Reservation.from_doc(doc))
        )
    )


def _below_commitments(month: Month, change: LimitChange, *, today: bool) -> bool:
    """Whether the changed month would allow less than it already uses or holds.

    Daily counts bind only while the month's pinned day is today; a new UTC day resets them.
    """
    if month.total_used() > month.cap_total or any(c.used() > c.cap for c in month.alloc.values()):
        return True
    if not today:
        return False
    if change.runs_per_day is not None and month.day_agent_max < month.day_agent_runs:
        return True
    return any(month.day_f0_max[s] < month.day_f0.get(s, 0) for s in change.f0_per_day)


def _outranks(overrun: str, price: str) -> bool:
    """Whether an overrun at ``overrun`` is at or above ``price``; unknown versions are."""
    try:
        return price_rank(overrun) >= price_rank(price)
    except KeyError:
        return True


def _apply(month: Month, change: LimitChange) -> None:
    if change.runs_per_day is not None:
        month.day_agent_max = change.runs_per_day
    if change.cap_total is not None:
        month.cap_total = change.cap_total
    for name, cap in change.caps.items():
        try:
            allocation = Allocation(name)
        except ValueError:
            raise BudgetError(f"unknown allocation {name}") from None
        month.counters(allocation).cap = cap
    month.direct_purposes = dict(month.direct_purposes) | dict(change.direct_purposes)
    month.day_f0_max = dict(month.day_f0_max) | dict(change.f0_per_day)


class OwnerOps:
    """Owner-only ledger commands (cooperative, APP-HARD)."""

    def __init__(self, ledger: Ledger, *, owner: str) -> None:
        """Wire the commands.

        Args:
            ledger (Ledger): The ledger, whose caller must be the owner.
            owner (str): The configured owner object id.
        """
        self._ledger = ledger
        self._store = ledger.store
        self._owner = owner

    def _require_owner(self) -> None:
        if self._ledger.caller != self._owner:
            raise NotOwnerError("owner commands run only as the owner")

    async def _transact(self, ops: list[Op]) -> None:
        await self._store.transact(ops)

    # --- open -------------------------------------------------------------------------

    async def _traces(self, key: str) -> bool:
        async for _ in self._store.scan(f"budgetfile:{key}:"):
            return True
        for prefix in ("res:", "devrun:", "quota:", "audit:"):
            async for versioned in self._store.scan(prefix):
                doc = versioned.doc
                if doc.get("month") == key and not (
                    prefix == "audit:" and doc.get("action") == "disable"
                ):
                    return True
        latest = await self._ledger.snapshots.latest()
        prior = latest.entities.get(month_row(key)) if latest else None
        return bool(prior and prior.get("state") != MonthState.PENDING_OPEN)

    async def open_month(self, file: BudgetFile) -> None:
        """Open a month disabled from its reviewed opening file.

        Raises:
            Refused: For a month other than the current or next, or any trace of the month.
        """
        self._require_owner()
        now = self._ledger.clock()
        key = file.month
        if file.n != 0 or key not in (month_key(now), next_month_key(month_key(now))):
            raise Refused("month")
        if file.price_version != PRICE_VERSION:
            raise BudgetError("price_version must be the current price table")
        existing = (await self._store.get([month_row(key)])).get(month_row(key))
        if existing is not None and existing.doc.get("state") != MonthState.PENDING_OPEN:
            raise Refused("trace")
        if await self._traces(key):
            raise Refused("trace")
        month = Month.from_doc(existing.doc) if existing else Month.empty(key)
        month.state = MonthState.OPEN
        month.enabled = False
        month.disabled_reason = month.disabled_reason or "opened"
        month.price_version = file.price_version
        month.cap_total = file.cap_total
        for name, cap in file.caps.items():
            month.counters(Allocation(name)).cap = cap
        month.direct_purposes = dict(file.direct_purposes)
        month.day_agent_max = file.agent_runs_per_day
        month.day_f0_max = {s: spec.records_per_day for s, spec in file.f0.items()}
        month.day = utc_day(now)
        month.changed_at = now.isoformat()
        month.switch_seq += 1
        ops: list[Op] = [
            Replace(existing.key, month.to_doc(), existing.etag)
            if existing
            else Insert(month_row(key), month.to_doc()),
            Insert(
                f"budgetfile:{key}:0",
                self._marker(file, 0, limits=self._limits(month, file)).to_doc(),
            ),
        ]
        for service, spec in file.f0.items():
            quota = Quota(service, key, spec.records_per_month, dict(spec.pre_reserved))
            ops.append(Insert(quota_row(service, key), quota.to_doc()))
        ops.append(
            audit_insert(
                now, self._ledger.caller, "open_month", key, blob=file.blob, seq=month.switch_seq
            )
        )
        await self._transact(ops)

    @staticmethod
    def _limits(month: Month, opening: BudgetFile) -> dict[str, Any]:
        quotas = {
            s: quota_limits(Quota(s, month.key, spec.records_per_month, dict(spec.pre_reserved)))
            for s, spec in opening.f0.items()
        }
        return month_limits(month) | {"quotas": quotas, "price_version": month.price_version}

    def _marker(self, file: BudgetFile, generation: int, **extra: Any) -> Marker:
        return Marker(
            month=file.month,
            n=file.n,
            blob=file.blob,
            predecessor=file.predecessor,
            generation=generation,
            caps=dict(file.caps),
            cap_total=file.cap_total,
            applied_at=self._ledger.clock().isoformat(),
            **extra,
        )

    # --- limits -----------------------------------------------------------------------

    async def set_limits(self, key: str, change: LimitChange) -> None:
        """Change an open month's limits now, enabled or not, today included.

        The month row takes the new values, a ``limits:`` record holds the month's limits
        after the change (what the comparison then expects of the row), and an audit row
        records them before and after, all in one transaction. The ledger must compare OK
        first, so a tampered limit is never made legitimate.

        Args:
            key (str): The month.
            change (LimitChange): The limits to change.

        Raises:
            BudgetError: For an empty or invalid change, or an unknown service.
            Refused: Without an OK comparison, for a month that isn't open, or below what
                the month already uses.
        """
        self._require_owner()
        change.check()
        for _ in range(5):
            # Every row written is read before the comparison: the write's etags then bind
            # it to what was compared, and a conflict compares again.
            found = (await self._store.get([month_row(key)])).get(month_row(key))
            month = Month.from_doc(found.doc) if found is not None else None
            keys = [quota_row(s, key) for s in sorted(month.day_f0_max)] if month else []
            rows = await self._store.get(keys) if keys else {}
            verdict, _ = await check(self._store, self._ledger.snapshots)
            if verdict.status != "OK":
                raise Refused(f"compare_{verdict.status.lower()}")
            if found is None or month is None:
                raise Refused("no_month")
            if month.state is not MonthState.OPEN:
                raise Refused("month_state")
            services = set(change.f0_per_day) | set(change.f0_per_month)
            if unknown := sorted(services - set(month.day_f0_max)):
                raise BudgetError(f"unknown f0 service {unknown[0]}")
            quotas = {Quota.from_doc(v.doc).service: v for v in rows.values()}
            before = self._held_limits(month, quotas)
            _apply(month, change)
            validate_caps({a.value: c.cap for a, c in month.alloc.items()},
                          cap_total=month.cap_total)  # fmt: skip
            now = self._ledger.clock()
            if _below_commitments(month, change, today=month.day == utc_day(now)):
                raise Refused("below_used")
            ops: list[Op] = [Replace(found.key, month.to_doc(), found.etag)]
            for service, cap in change.f0_per_month.items():
                quota = Quota.from_doc(quotas[service].doc)
                if cap < quota.used + quota.reserved + sum(quota.pre_reserved.values()):
                    raise Refused("below_used")  # held evaluation records included
                quota.soft_cap = cap
                ops.append(Replace(quotas[service].key, quota.to_doc(), quotas[service].etag))
                quotas[service] = replace(quotas[service], doc=quota.to_doc())
            after = self._held_limits(month, quotas)
            # A lost record's audit still holds its number: never reuse one.
            used = [int(v.doc["seq"]) async for v in self._store.scan(f"limits:{key}:")]
            used += [
                int(v.doc.get("detail", {}).get("seq", 0))
                async for v in self._store.scan("audit:")
                if v.doc.get("action") == "set_limits" and v.doc.get("month") == key
            ]
            seq = 1 + max(used, default=0)
            record = LimitsRecord(key, month.generation, seq, after, now.isoformat())
            ops += [
                Insert(limits_row(key, seq), record.to_doc()),
                audit_insert(
                    now,
                    self._ledger.caller,
                    "set_limits",
                    key,
                    seq=seq,
                    generation=month.generation,
                    before=before,
                    after=after,
                ),
            ]
            try:
                await self._transact(ops)
                return
            except (LedgerConflictError, LedgerExistsError):
                continue
        raise LedgerUnavailableError

    @staticmethod
    def _held_limits(month: Month, quotas: Mapping[str, Versioned]) -> dict[str, Any]:
        """The month's limits as a marker records them, with its quotas' soft caps."""
        held = {s: quota_limits(Quota.from_doc(v.doc)) for s, v in sorted(quotas.items())}
        return month_limits(month) | {"quotas": held, "price_version": month.price_version}

    # --- enable / disable -------------------------------------------------------------

    async def enable(self, key: str, *, expect_stop: tuple[str, int] | None = None) -> None:
        """Turn spending on (R161-01, R161-02).

        The owner's own comparison must be OK now, and the latest snapshot must hold the
        month as it is now: a mismatch stop changes the month, so the OK from before the
        failure can never clear it.

        Args:
            key (str): The month.
            expect_stop (tuple[str, int] | None): Only lift this stop (reason and
                switch sequence); anything since, such as an owner disable, stands.

        Raises:
            Refused: Without an OK comparison and a fresh matching OK snapshot newer than
                the last open, write-off or mismatch stop; without positive total and
                ``dev`` headroom; after an overrun, until the price table changed; or
                when the expected stop isn't the current one.
        """
        self._require_owner()
        verdict, _ = await check(self._store, self._ledger.snapshots)
        if verdict.status != "OK":
            raise Refused(f"compare_{verdict.status.lower()}")
        for _ in range(5):
            found = (await self._store.get([month_row(key)])).get(month_row(key))
            if found is None:
                raise Refused("no_month")
            month = Month.from_doc(found.doc)
            if month.state is not MonthState.OPEN:
                raise Refused("month_state")
            if expect_stop is not None and (month.disabled_reason, month.switch_seq) != expect_stop:
                raise Refused("stop_changed")
            if problem := await self._ledger.health_problem(month):
                raise Refused(problem)
            latest = await self._ledger.snapshots.latest()
            snapped = latest.entities.get(month_row(key)) if latest else None
            now_held = (month.generation, month.changed_at, month.price_version)
            if snapped is None or now_held != (
                snapped.get("generation"),
                snapped.get("changed_at"),
                snapped.get("price_version"),
            ):
                # It must include this open, write-off or reprice, whatever the clock read.
                raise Refused("health_snapshot_older")
            if month.mismatch_seq and int(snapped.get("switch_seq", 0)) < month.mismatch_seq:
                # Only a snapshot taken since the mismatch stop proves it resolved, whatever
                # switches came after it; the OK from before the failure never clears it.
                raise Refused("health_snapshot_older")
            if problem := month.enable_problem():
                raise Refused(problem)
            # Enable never changes the version: a new one arrives only through reprice.
            if month.price_version != PRICE_VERSION:
                raise Refused("price_version")
            if month.overrun_price_version is not None:
                if _outranks(month.overrun_price_version, month.price_version):
                    raise Refused("overrun_uncorrected")
                month.overrun_price_version = None
            before = month.disabled_reason
            month.enabled, month.disabled_reason, month.mismatch_seq = True, None, 0
            month.switch_seq += 1
            now = self._ledger.clock()
            try:
                await self._transact(
                    [
                        Replace(found.key, month.to_doc(), found.etag),
                        audit_insert(
                            now,
                            self._ledger.caller,
                            "enable",
                            key,
                            was=before,
                            price_version=month.price_version,
                            seq=month.switch_seq,
                            snapshot_id=latest.id if latest else None,
                        ),
                    ]
                )
                return
            except LedgerConflictError:
                continue
        raise LedgerUnavailableError

    async def reprice(self, key: str) -> None:
        """Move a disabled month forward to this build's price version (design §6.6).

        The only price change after opening: audited, a switch, and it moves
        ``changed_at``, so ``enable`` needs a new snapshot holding the new version.
        Outstanding reservations keep their own version; a run spans no version.

        Raises:
            Refused: Without an open, disabled month; while a run isn't closed; unless
                the build's version outranks both the month's and any unresolved overrun.
        """
        self._require_owner()
        for _ in range(5):
            found = (await self._store.get([month_row(key)])).get(month_row(key))
            if found is None:
                raise Refused("no_month")
            month = Month.from_doc(found.doc)
            if month.state is not MonthState.OPEN:
                raise Refused("month_state")
            if month.enabled:
                raise Refused("enabled")
            try:
                target, now_at = price_rank(PRICE_VERSION), price_rank(month.price_version)
            except KeyError:
                raise Refused("price_unknown") from None
            if target <= now_at:
                raise Refused("not_forward")
            overrun = month.overrun_price_version
            if overrun is not None and _outranks(overrun, PRICE_VERSION):
                raise Refused("overrun_uncorrected")
            async for versioned in self._store.scan("devrun:"):
                run = Run.from_doc(versioned.doc)
                if run.month == key and run.state is not RunState.CLOSED:
                    raise Refused("runs_open")
            before, now = month.price_version, self._ledger.clock()
            month.price_version, month.overrun_price_version = PRICE_VERSION, None
            month.changed_at = now.isoformat()
            month.switch_seq += 1
            detail = {"from": before, "to": PRICE_VERSION, "overrun": overrun}
            try:
                # Under the month row's ETag: a claim or another switch meanwhile retries.
                await self._transact(
                    [
                        Replace(found.key, month.to_doc(), found.etag),
                        audit_insert(
                            now, self._ledger.caller, "reprice", key, seq=month.switch_seq, **detail
                        ),
                    ]
                )
                return
            except LedgerConflictError:
                continue
        raise LedgerUnavailableError

    async def disable(self) -> dict[str, int]:
        """The kill switch: current and next month off together; a placeholder if absent.

        Returns:
            dict[str, int]: Outstanding ``SENT`` and ``UNKNOWN`` totals (micro-USD).
        """
        self._require_owner()
        now = self._ledger.clock()
        await self._stop([month_key(now), next_month_key(month_key(now))], "kill_switch", now)
        totals = {"sent": 0, "unknown": 0}
        async for versioned in self._store.scan("res:"):
            res = Reservation.from_doc(versioned.doc)
            if res.state is ResState.SENT:
                totals["sent"] += res.max_cost
            elif res.state is ResState.UNKNOWN:
                totals["unknown"] += res.max_cost
        return totals

    async def _stop(
        self,
        keys: list[str],
        reason: str,
        now: datetime,
        *,
        only_from: tuple[int, int] | None = None,
    ) -> dict[str, int]:
        """Turn the months off in one transaction, each with its switch audit.

        A lost response is settled by re-reading: done only if every month carries this
        stop. Returns each month's switch sequence for this stop.

        Args:
            keys (list[str]): The months.
            reason (str): The stop's reason.
            now (datetime): The audit time.
            only_from (tuple[int, int] | None): Stop only a month still enabled at this
                switch sequence and generation, on every attempt; any other switch
                made meanwhile, such as an owner stop, stands.

        Raises:
            Refused: ``stop_changed`` when ``only_from`` no longer holds.
        """
        for _ in range(5):
            rows = await self._store.get([month_row(k) for k in keys])
            ops: list[Op] = []
            seqs: dict[str, int] = {}
            for key in keys:
                found = rows.get(month_row(key))
                month = Month.from_doc(found.doc) if found else Month.empty(key)
                if only_from is not None and (
                    not month.enabled or (month.switch_seq, month.generation) != only_from
                ):
                    raise Refused("stop_changed")
                month.enabled, month.disabled_reason = False, reason
                month.switch_seq += 1
                seqs[key] = month.switch_seq
                ops.append(
                    Replace(found.key, month.to_doc(), found.etag)
                    if found
                    else Insert(month_row(key), month.to_doc())
                )
                ops.append(
                    audit_insert(
                        now, self._ledger.caller, "disable", key, reason=reason, seq=seqs[key]
                    )
                )
            try:
                await self._transact(ops)
                return seqs
            except (LedgerConflictError, LedgerExistsError):
                continue
            except LedgerUnavailableError:
                after = await self._store.get([month_row(k) for k in keys])
                stopped = [Month.from_doc(v.doc) for v in after.values()]
                if len(stopped) == len(keys) and all(
                    (m.enabled, m.disabled_reason, m.switch_seq) == (False, reason, seqs[m.key])
                    for m in stopped
                ):
                    return seqs
        raise LedgerUnavailableError

    # --- close and billing ------------------------------------------------------------

    async def close_month(self, key: str) -> None:
        """After the month ends: archive every unknown (still counted) and close."""
        self._require_owner()
        now = self._ledger.clock()
        if now < month_end(key):
            raise Refused("month_not_ended")
        await Runs(self._ledger).reconcile()
        held: list[Versioned] = []
        async for versioned in self._store.scan("res:"):
            res = Reservation.from_doc(versioned.doc)
            if res.month != key:
                continue
            if res.state in (ResState.RESERVED, ResState.SENT):
                raise Refused("outstanding")
            if res.state is ResState.UNKNOWN:
                held.append(versioned)
        for start in range(0, len(held), 90):
            ops: list[Op] = []
            for versioned in held[start : start + 90]:
                res = Reservation.from_doc(versioned.doc)
                res.state = ResState.ARCHIVED_LIABILITY
                ops.append(Replace(versioned.key, res.to_doc(), versioned.etag))
            await self._transact(ops)
        found = (await self._store.get([month_row(key)])).get(month_row(key))
        if found is None:
            raise Refused("no_month")
        month = Month.from_doc(found.doc)
        month.state, month.enabled, month.disabled_reason = MonthState.CLOSED, False, "closed"
        month.switch_seq += 1
        await self._transact(
            [
                Replace(found.key, month.to_doc(), found.etag),
                audit_insert(
                    now,
                    self._ledger.caller,
                    "close_month",
                    key,
                    archived=len(held),
                    seq=month.switch_seq,
                ),
            ]
        )

    async def record_billing(self, key: str, amount: int) -> None:
        """Record reconciled billing as an audit entity only (L13: never reopens)."""
        self._require_owner()
        now = self._ledger.clock()
        await self._transact(
            [audit_insert(now, self._ledger.caller, "record_billing", key, amount=amount)]
        )

    # --- loss: write-off and top-up ---------------------------------------------------

    async def write_off(self, chain: list[BudgetFile], topup: BudgetFile) -> None:
        """Charge the lost month at worst case under a new generation; add the top-up.

        Args:
            chain (list[BudgetFile]): Every committed file already applied, from the
                opening file (n = 0) in order, read from ``origin/main``.
            topup (BudgetFile): The new reviewed top-up (n = len(chain)).

        Raises:
            Refused: If the month is enabled; the chain is broken or any applied file's
                marker is missing (``chain``); a different file claims an applied number;
                or a month row names an unpublished overrun version (``price_unknown``).
                Re-running the same file is a no-op.
        """
        self._require_owner()
        now = self._ledger.clock()
        key = topup.month
        markers = {int(v.doc["n"]): v.doc async for v in self._store.scan(f"budgetfile:{key}:")}
        if topup.n in markers:
            if markers[topup.n]["blob"] == topup.blob:
                return
            raise Refused("topup_reused")
        if not chain or chain[0].n != 0 or [f.n for f in chain] != list(range(len(chain))):
            raise Refused("chain")
        for earlier, later in zip(chain, [*chain[1:], topup], strict=True):
            if later.predecessor != earlier.blob or later.month != key:
                raise Refused("chain")
        # Every applied file 0..n-1 has its marker: a gap, or none at all, proves nothing.
        if (
            topup.n != len(chain)
            or sorted(markers) != list(range(len(chain)))
            or any(markers[n]["blob"] != chain[n].blob for n in markers)
        ):
            raise Refused("chain")
        found = (await self._store.get([month_row(key)])).get(month_row(key))
        current = Month.from_doc(found.doc) if found else None
        if current is not None and current.enabled:
            raise Refused("enabled")
        latest = await self._ledger.snapshots.latest()
        snap_doc = latest.entities.get(month_row(key)) if latest else None
        snapped = Month.from_doc(snap_doc) if snap_doc else None
        for row in (current, snapped):
            if row is not None and row.overrun_price_version is not None:
                try:
                    price_rank(row.overrun_price_version)
                except KeyError:
                    raise Refused("price_unknown") from None
        generation = 1 + max(
            [m.generation for m in (current, snapped) if m is not None]
            + [int(d.get("generation", 0)) for d in markers.values()]
            + [g async for g in self._generations(key)]
        )
        opening = chain[0]
        snapshot_docs = latest.entities if latest else {}
        # The owner's latest change the snapshot proves outlives the lost row; else the files.
        proven = (proven_limits(key, snapped.generation, snapshot_docs) if snapped else None) or {}
        month = Month.empty(key)
        month.state, month.enabled, month.disabled_reason = MonthState.OPEN, False, "written_off"
        month.generation = generation
        month.price_version = await self._recovered_price(key, chain, markers, current, latest)
        month.direct_purposes = dict(proven.get("direct_purposes", opening.direct_purposes))
        month.day_agent_max = int(proven.get("day_agent_max", opening.agent_runs_per_day))
        month.day_f0_max = dict(
            proven.get("day_f0_max", {s: spec.records_per_day for s, spec in opening.f0.items()})
        )
        month.day = utc_day(now)
        # Today's counts start exhausted and never below what today is proven to have used.
        runs_today, records_today = day_use(
            key,
            month.day,
            [Reservation.from_doc(v.doc) async for v in self._store.scan("res:")],
            [Run.from_doc(v.doc) async for v in self._store.scan("devrun:")],
        )
        same_day = [m for m in (current, snapped) if m is not None and m.day == month.day]
        month.day_agent_runs = max(
            [month.day_agent_max, runs_today] + [m.day_agent_runs for m in same_day]
        )
        month.day_f0 = {
            s: max(
                [month.day_f0_max.get(s, 0), records_today.get(s, 0)]
                + [m.day_f0.get(s, 0) for m in same_day]
            )
            for s in {*month.day_f0_max, *records_today}
        }
        month.changed_at = now.isoformat()
        cum_total = max(sum(f.cap_total for f in chain), int(proven.get("cap_total", 0)))
        from_entities, entity_overrun = await self._entity_total(key, markers)
        # The snapshot's floor includes what its open runs held beyond their budgets: the
        # same floor the comparison uses to accept this write-off's coverage.
        snapshot_floor = snapshot_liability(snap_doc, snapshot_docs)
        # A stop for an overrun survives the loss of the row that recorded it.
        overrun = highest_price(
            *(m.overrun_price_version for m in (current, snapped) if m is not None),
            entity_overrun,
            _snapshot_overrun(key, snapshot_docs),
        )
        covered = 0
        for allocation in Allocation:
            approved = int(proven.get("caps", {}).get(allocation.value, 0))
            cum = max(sum(f.caps.get(allocation.value, 0) for f in chain), approved)
            dev = allocation is Allocation.DEV
            known = max(
                [m.counters(allocation).used() for m in (current, snapped) if m is not None]
                + ([from_entities, snapshot_floor] if dev else [0])
            )
            if known > cum:
                # A known overrun stays one after write-off, at the highest proven version.
                overrun = highest_price(overrun, month.price_version)
            written = max(cum, known)
            month.alloc[allocation] = Counters(
                cap=cum + topup.caps.get(allocation.value, 0), written_off=written
            )
            covered += written
        month.cap_total = max(cum_total, covered) + topup.cap_total
        month.overrun_price_version = overrun
        audited = [
            int(v.doc.get("detail", {}).get("seq", 0))
            async for v in self._store.scan("audit:")
            if v.doc.get("month") == key
        ]
        # A lost row may hide later switches; never reuse a sequence an audit recorded.
        month.switch_seq = 1 + max([m.switch_seq for m in (current, snapped) if m] + audited + [0])
        ops: list[Op] = [
            Replace(found.key, month.to_doc(), found.etag)
            if found
            else Insert(month_row(key), month.to_doc())
        ]
        quota_ops, quotas = await self._quota_ops(
            key, opening, latest, generation, proven.get("quotas", {})
        )
        ops += quota_ops
        limits = month_limits(month) | {"quotas": quotas, "price_version": month.price_version}
        ops.append(
            Insert(
                f"budgetfile:{key}:{topup.n}",
                self._marker(
                    topup,
                    generation,
                    covered_liability=covered,
                    snapshot_id=latest.id if latest else None,
                    limits=limits,
                ).to_doc(),
            )
        )
        ops.append(
            audit_insert(
                now,
                self._ledger.caller,
                "write_off",
                key,
                generation=generation,
                seq=month.switch_seq,
            )
        )
        await self._transact(ops)

    async def _recovered_price(
        self,
        key: str,
        chain: list[BudgetFile],
        markers: Mapping[int, Mapping[str, Any]],
        current: Month | None,
        latest: Snapshot | None,
    ) -> str:
        """The highest price version provable for a month being written off (design §6.6).

        Versions only move forward, so the highest proven one is the latest authorized.
        Proof is the committed chain and its markers, ``reprice`` audits, the latest
        snapshot's priced month row and reservations, and surviving reservations. An
        unpriced placeholder proves nothing, and a missing row never lowers the result.

        Raises:
            Refused: ``price_unknown`` for an unpublished version anywhere;
                ``price_unproven`` when a surviving priced row is above every proof.
        """
        proofs = [chain[0].price_version]
        proofs += [
            str(doc.get("limits", {}).get("price_version") or "") for doc in markers.values()
        ]
        async for versioned in self._store.scan("audit:"):
            doc = versioned.doc
            if doc.get("month") == key and doc.get("action") == "reprice":
                proofs.append(str(doc.get("detail", {}).get("to") or ""))
        docs = latest.entities if latest else {}
        snap_doc = docs.get(month_row(key))
        if snap_doc and snap_doc.get("state") != MonthState.PENDING_OPEN:
            proofs.append(str(snap_doc.get("price_version") or ""))
        reservations = [d for k, d in docs.items() if k.startswith("res:")]
        reservations += [v.doc async for v in self._store.scan("res:")]
        proofs += [str(d.get("price_version") or "") for d in reservations if d.get("month") == key]
        try:
            ranks = {version: price_rank(version) for version in proofs if version}
        except KeyError:
            raise Refused("price_unknown") from None
        if not ranks:
            raise Refused("price_unproven")
        price = max(ranks, key=ranks.__getitem__)
        if current is not None and current.state is not MonthState.PENDING_OPEN:
            try:
                surviving = price_rank(current.price_version)
            except KeyError:
                raise Refused("price_unknown") from None
            if surviving > ranks[price]:
                raise Refused("price_unproven")  # a row no evidence supports
        return price

    async def _entity_total(
        self, key: str, markers: Mapping[int, Mapping[str, Any]]
    ) -> tuple[int, str | None]:
        """What surviving entities record since the last write-off, and any overrun.

        The last write-off's covered liability, plus everything charged in its generation
        or later: settled actuals, held maximums, and each untransferred run at its
        budget or more if its counters or children show more. An earlier
        generation's excess counts only until a write-off folds it. Never undercounts.

        Returns:
            tuple[int, str | None]: The total, and the price version of a surviving
            reservation that overran its estimate, if any.
        """
        last = max((m for n, m in markers.items() if n > 0), key=lambda m: m["n"], default=None)
        base = int(last["covered_liability"]) if last else 0
        since = int(last["generation"]) if last else 0
        open_runs: dict[str, Run] = {}
        async for versioned in self._store.scan("devrun:"):
            run = Run.from_doc(versioned.doc)
            if run.month == key and run.generation >= since and not run.transferred:
                open_runs[run.id] = run
        children: dict[str, int] = {}
        total, overrun = base, None
        async for versioned in self._store.scan("res:"):
            res = Reservation.from_doc(versioned.doc)
            if res.month != key:
                continue
            if overran(res):
                overrun = highest_price(overrun, res.price_version)
            if res.generation < since:
                unfolded = (res.excess_generation or 0) >= since
                if res.excess_recorded and res.actual_cost is not None and unfolded:
                    total += res.actual_cost - res.max_cost
                continue
            if res.run_id in open_runs:
                children[res.run_id] = children.get(res.run_id, 0) + liability(res)
            else:
                total += liability(res)
        for run in open_runs.values():
            total += max(run.budget, run.open + run.unknown + run.settled, children.get(run.id, 0))
        return total, overrun

    async def _generations(self, key: str) -> Any:
        for prefix in ("res:", "devrun:"):
            async for versioned in self._store.scan(prefix):
                if versioned.doc.get("month") == key:
                    yield int(versioned.doc.get("generation", 0))

    async def _quota_ops(
        self,
        key: str,
        opening: BudgetFile,
        latest: Snapshot | None,
        generation: int,
        proven: Mapping[str, Mapping[str, Any]],
    ) -> tuple[list[Op], dict[str, dict[str, Any]]]:
        """Keep a quota only if provable from the snapshot; otherwise exhaust it.

        Provable means the surviving row follows legally from its snapshot (same limits
        and generation, no less used), every reservation it tracked in the snapshot still
        exists (a vanished SENT is never a release), and the row agrees with the
        surviving reservations. Anything less exhausts the service for the month, at the
        owner's proven monthly records if any, else the opening file's.

        Returns:
            tuple[list[Op], dict[str, dict[str, Any]]]: The writes, and every quota's
            limits afterwards (what the write-off's marker records).
        """
        ops: list[Op] = []
        limits: dict[str, dict[str, Any]] = {}
        current = [Reservation.from_doc(v.doc) async for v in self._store.scan("res:")]
        present = {r.id for r in current}
        snapshot_docs = latest.entities if latest else {}
        for service, spec in opening.f0.items():
            row = quota_row(service, key)
            found = (await self._store.get([row])).get(row)
            snap = snapshot_docs.get(row)
            if found is not None and snap is not None:
                now_q, then_q = Quota.from_doc(found.doc), Quota.from_doc(snap)
                tracked = [
                    d["id"]
                    for k, d in snapshot_docs.items()
                    if k.startswith("res:")
                    and d.get("month") == key
                    and d.get("service") == service
                    and int(d.get("generation", 0)) >= then_q.generation
                ]
                legal = (quota_limits(now_q), now_q.generation) == (
                    quota_limits(then_q),
                    then_q.generation,
                ) and now_q.used >= then_q.used
                if legal and set(tracked) <= present and quota_consistent(now_q, current):
                    limits[service] = quota_limits(now_q)
                    continue
            cap = int(proven.get(service, {}).get("soft_cap", spec.records_per_month))
            quota = Quota(service, key, cap, dict(spec.pre_reserved))
            quota.used = quota.written_off = cap
            quota.generation = generation
            limits[service] = quota_limits(quota)
            ops.append(
                Replace(row, quota.to_doc(), found.etag) if found else Insert(row, quota.to_doc())
            )
        return ops, limits

    # --- selftest ---------------------------------------------------------------------

    async def selftest(self, key: str) -> dict[str, str]:
        """The recorded $0 real-table run; never enables a month that was disabled.

        Only the current month: a reservation always lands there. It restores only its
        own stop, so an owner's stop made meanwhile stands, and a check that fails
        cleans up after itself and makes ``result`` FAILED.

        Returns:
            dict[str, str]: What each step showed, and ``result`` (``ok`` or ``FAILED``).

        Raises:
            Refused: For any month but the current one, before any write.
        """
        self._require_owner()
        if key != month_key(self._ledger.clock()):
            raise Refused("month")
        report: dict[str, str] = {}
        found = (await self._store.get([month_row(key)])).get(month_row(key))
        if found is None:
            raise Refused("no_month")
        failed = False
        start = Month.from_doc(found.doc)
        if start.enabled:
            attempt = Attempt(AiOperation.EMBEDDINGS, b'{"input":["x"]}')
            async with spend_scope(DirectScope(SELFTEST_PURPOSE)):
                res_id = await self._ledger.reserve(attempt)
            await self._ledger.release(res_id)
            report["reserve_release"] = "ok"
            try:
                # Only over the switch found at the start: an owner stop since stands.
                seqs = await self._stop(
                    [key],
                    "selftest",
                    self._ledger.clock(),
                    only_from=(start.switch_seq, start.generation),
                )
            except Refused as refusal:
                report["disabled_refuses"] = f"skipped: {refusal.reason}"
                report["restored"] = f"left disabled: {refusal.reason}"
            else:
                try:
                    async with spend_scope(DirectScope(SELFTEST_PURPOSE)):
                        leaked = await self._ledger.reserve(attempt)
                    await self._ledger.release(leaked)
                    report["disabled_refuses"], failed = "FAILED", True
                except Refused:
                    report["disabled_refuses"] = "ok"
                try:
                    await self.enable(key, expect_stop=("selftest", seqs[key]))
                    report["restored"] = "enabled"
                except Refused as refusal:
                    report["restored"] = f"left disabled: {refusal.reason}"
                    failed = failed or refusal.reason != "stop_changed"
        else:
            report["reserve_release"] = "skipped: month disabled at start"
            report["restored"] = "left disabled"
        report["reconcile"] = str(await Runs(self._ledger).reconcile())
        verdict, _ = await check(self._store, self._ledger.snapshots)
        report["compare"] = verdict.status
        failed = failed or verdict.status != "OK"
        report["result"] = "FAILED" if failed else "ok"
        return report


async def verify(ledger: Ledger) -> Verdict:
    """Writer-side check at every worker execution and local session start.

    ``UNCERTAIN`` blocks this execution's admissions; a confirmed ``MISMATCH`` also
    disables every open month until a valid owner ``enable``.
    """
    verdict, docs = await check(ledger.store, ledger.snapshots)
    if verdict.status == "UNCERTAIN":
        ledger.blocked = "compare_uncertain"
    elif verdict.status == "MISMATCH":
        ledger.blocked = "compare_mismatch"
        now = ledger.clock()
        for key in (k for k in (docs or {}) if k.startswith("month:")):
            await _disable_on_mismatch(ledger, key, now)
    return verdict


async def maintain(ledger: Ledger) -> Verdict:
    """What every worker execution and local azure-mode session runs first.

    The snapshot check, then the reconciler: abandoned claims, dead runs and stranded
    closes are finished even while no queue work starts (R160-03).

    Args:
        ledger (Ledger): The ledger for this process's identity.

    Returns:
        Verdict: The check's outcome; ``UNCERTAIN`` and ``MISMATCH`` block admissions.
    """
    verdict = await verify(ledger)
    await Runs(ledger).reconcile()
    return verdict


async def _disable_on_mismatch(ledger: Ledger, key: str, now: datetime) -> None:
    for _ in range(5):  # a busy ledger may change the row; re-read and try again
        found = (await ledger.store.get([key])).get(key)
        if found is None:
            return
        month = Month.from_doc(found.doc)
        month.enabled, month.disabled_reason = False, "snapshot_mismatch"
        month.switch_seq += 1
        month.mismatch_seq = month.switch_seq
        try:
            await ledger.store.transact(
                [
                    Replace(key, month.to_doc(), found.etag),
                    audit_insert(
                        now,
                        ledger.caller,
                        "disable",
                        month.key,
                        reason="mismatch",
                        seq=month.switch_seq,
                    ),
                ]
            )
            return
        except LedgerConflictError:
            continue
