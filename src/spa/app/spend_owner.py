"""Owner control of the ledger, loss handling and snapshots (§6.6, §14.2, R161, R162).

A month opens disabled from a reviewed budget file and is enabled only on a fresh
healthy snapshot that includes it. A loss is never a fresh allowance: the month stops,
an authorized write-off charges the cumulative approved allowance (or more, if more is
known) under a new generation, and a reviewed top-up adds headroom. Snapshots are
append-only; a failed comparison publishes non-OK health and never becomes a baseline.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation
from typing import Any, Final

from spa.app.ai import AiOperation, Attempt
from spa.app.ledger_store import (
    Health,
    Insert,
    LedgerConflictError,
    LedgerStore,
    LedgerUnavailableError,
    Op,
    Replace,
    Snapshot,
    SnapshotStore,
    Versioned,
)
from spa.app.prices import PRICE_VERSION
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
    Marker,
    Month,
    MonthState,
    Quota,
    Reservation,
    ResState,
    month_end,
    month_key,
    month_limits,
    next_month_key,
    utc_day,
    validate_caps,
)
from spa.domain.ledger_compare import Comparison, compare

SCAN_ATTEMPTS: Final = 3
"""A scan during which a month row changed is repeated this many times."""


class NotOwnerError(PermissionError):
    """An owner command was run by another identity."""


def _micro(value: object, name: str) -> int:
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
    caps = {str(k): _micro(v, f"allocations_usd.{k}") for k, v in allocations.items()}
    cap_total = _micro(data.get("cap_total_usd"), "cap_total_usd")
    n = data.get("topup", 0)
    if not isinstance(n, int) or n < 0:
        raise BudgetError("topup must be a non-negative integer")
    if n == 0:
        validate_caps(caps, cap_total=cap_total)
        if data.get("price_version") != PRICE_VERSION:
            raise BudgetError("price_version must be the current price table")
    else:
        for name, cap in caps.items():
            if Allocation(name) in INACTIVE and cap != 0:
                raise BudgetError(f"inactive allocation {name} must have cap 0 (CR-1)")
    predecessor = data.get("predecessor")
    if (n == 0) != (predecessor is None):
        raise BudgetError("a top-up names its predecessor; an opening file doesn't")
    purposes = data.get("direct_purposes_usd") or {}
    runs = data.get("agent_runs_per_day", 0)
    if not isinstance(runs, int) or not 0 <= runs <= 60:
        raise BudgetError("agent_runs_per_day must be 0..60 (C4)")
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
            str(k): _micro(v, f"direct_purposes_usd.{k}") for k, v in purposes.items()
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


def _compare(prev: Snapshot | None, docs: dict[str, Any]) -> Comparison:
    """A comparison that treats an unreadable entity as a mismatch, never a crash."""
    try:
        return compare(prev.entities if prev else None, prev.id if prev else None, docs)
    except (ValueError, KeyError, TypeError, AttributeError):
        return Comparison("MISMATCH", ("malformed",))


async def check(
    store: LedgerStore, snapshots: SnapshotStore
) -> tuple[Verdict, dict[str, Any] | None]:
    """Compare the table now with the latest good snapshot (two stable scans for MISMATCH)."""
    try:
        prev = await snapshots.latest()
        first = await stable_scan(store)
    except LedgerUnavailableError:
        return Verdict("UNCERTAIN", ("unreadable",)), None
    if first is None:
        return Verdict("UNCERTAIN", ("unstable",)), None
    result = _compare(prev, first)
    if result.status == "OK":
        return Verdict("OK"), first
    second = await stable_scan(store)
    if second is None:
        return Verdict("UNCERTAIN", ("unstable",)), None
    again = _compare(prev, second)
    if again.status == "OK":
        return Verdict("UNCERTAIN", ("changed",)), None
    return Verdict("MISMATCH", again.reasons), second


def next_snapshot_id(now: datetime, prev_id: str | None) -> str:
    """A sortable id strictly greater than ``prev_id``: ``<UTC time>-<sequence>``."""
    stamp = now.astimezone(UTC).strftime("%Y%m%dT%H%M%S%fZ")
    if prev_id is not None:
        prev_stamp, _, prev_seq = prev_id.partition("-")
        if stamp <= prev_stamp:
            return f"{prev_stamp}-{int(prev_seq) + 1:08d}"
    return f"{stamp}-{0:08d}"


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
        """Compare, append a snapshot only when OK, and always publish health.

        Any failure publishes ``UNCERTAIN``, so an earlier OK never stays in place.
        """
        try:
            return await self._run()
        except Exception:
            now = self._clock()
            prev_id = await self._snapshots.latest_id()
            await self._snapshots.publish(Health("UNCERTAIN", now.isoformat(), prev_id, {}))
            return Verdict("UNCERTAIN", ("failed",))

    async def _run(self) -> Verdict:
        now = self._clock()
        verdict, docs = await check(self._store, self._snapshots)
        prev_id = await self._snapshots.latest_id()
        generations = {
            d["key"]: int(d["generation"])
            for k, d in (docs or {}).items()
            if k.startswith("month:")
        }
        snapshot_id = prev_id
        if verdict.status == "OK" and docs is not None:
            snapshot_id = next_snapshot_id(now, prev_id)
            await self._snapshots.append(Snapshot(snapshot_id, now.isoformat(), prev_id, docs))
        await self._snapshots.publish(
            Health(verdict.status, now.isoformat(), snapshot_id, generations)
        )
        return verdict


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
            s: {"soft_cap": spec.records_per_month, "pre_reserved": dict(spec.pre_reserved)}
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

    # --- enable / disable -------------------------------------------------------------

    async def enable(self, key: str) -> None:
        """Turn spending on (R161-01, R161-02).

        Raises:
            Refused: Without a fresh matching OK snapshot newer than the last open or
                write-off; without positive total and ``dev`` headroom; or after an
                overrun, until the price table (and its overheads) changed.
        """
        self._require_owner()
        for _ in range(5):
            found = (await self._store.get([month_row(key)])).get(month_row(key))
            if found is None:
                raise Refused("no_month")
            month = Month.from_doc(found.doc)
            if month.state is not MonthState.OPEN:
                raise Refused("month_state")
            if problem := await self._ledger.health_problem(month):
                raise Refused(problem)
            latest = await self._ledger.snapshots.latest()
            snapped = latest.entities.get(month_row(key)) if latest else None
            if snapped is None or (snapped.get("generation"), snapped.get("changed_at")) != (
                month.generation,
                month.changed_at,
            ):
                raise Refused("health_snapshot_older")  # it must include this open/write-off
            if problem := month.enable_problem():
                raise Refused(problem)
            if month.overrun_price_version is not None:
                if month.overrun_price_version == PRICE_VERSION:
                    raise Refused("overrun_uncorrected")
                month.price_version, month.overrun_price_version = PRICE_VERSION, None
            before = month.disabled_reason
            month.enabled, month.disabled_reason = True, None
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
                        ),
                    ]
                )
                return
            except LedgerConflictError:
                continue
        raise LedgerUnavailableError

    async def disable(self) -> dict[str, int]:
        """The kill switch: current and next month off; a placeholder if next is absent.

        Returns:
            dict[str, int]: Outstanding ``SENT`` and ``UNKNOWN`` totals (micro-USD).
        """
        self._require_owner()
        now = self._ledger.clock()
        for key in (month_key(now), next_month_key(month_key(now))):
            await self._set_disabled(key, "kill_switch", now)
        totals = {"sent": 0, "unknown": 0}
        async for versioned in self._store.scan("res:"):
            res = Reservation.from_doc(versioned.doc)
            if res.state is ResState.SENT:
                totals["sent"] += res.max_cost
            elif res.state is ResState.UNKNOWN:
                totals["unknown"] += res.max_cost
        return totals

    async def _set_disabled(self, key: str, reason: str, now: datetime) -> None:
        for _ in range(5):
            found = (await self._store.get([month_row(key)])).get(month_row(key))
            month = Month.from_doc(found.doc) if found else Month.empty(key)
            month.enabled, month.disabled_reason = False, reason
            month.switch_seq += 1
            write: Op = (
                Replace(found.key, month.to_doc(), found.etag)
                if found
                else Insert(month_row(key), month.to_doc())
            )
            try:
                await self._transact(
                    [
                        write,
                        audit_insert(
                            now,
                            self._ledger.caller,
                            "disable",
                            key,
                            reason=reason,
                            seq=month.switch_seq,
                        ),
                    ]
                )
                return
            except LedgerConflictError:
                continue
            except Exception:
                if found is None:
                    continue
                raise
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
        month.state, month.enabled = MonthState.CLOSED, False
        await self._transact(
            [
                Replace(found.key, month.to_doc(), found.etag),
                audit_insert(now, self._ledger.caller, "close_month", key, archived=len(held)),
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
            Refused: If the month is enabled, the chain is broken, or a different file
                claims an applied number. Re-running the same file is a no-op.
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
        if topup.n != len(chain) or any(
            n < len(chain) and markers[n]["blob"] != chain[n].blob for n in markers
        ):
            raise Refused("chain")
        found = (await self._store.get([month_row(key)])).get(month_row(key))
        current = Month.from_doc(found.doc) if found else None
        if current is not None and current.enabled:
            raise Refused("enabled")
        latest = await self._ledger.snapshots.latest()
        snap_doc = latest.entities.get(month_row(key)) if latest else None
        snapped = Month.from_doc(snap_doc) if snap_doc else None
        generation = 1 + max(
            [m.generation for m in (current, snapped) if m is not None]
            + [int(d.get("generation", 0)) for d in markers.values()]
            + [g async for g in self._generations(key)]
        )
        opening = chain[0]
        month = Month.empty(key)
        month.state, month.enabled, month.disabled_reason = MonthState.OPEN, False, "written_off"
        month.generation = generation
        month.price_version = current.price_version if current else opening.price_version
        month.direct_purposes = dict(opening.direct_purposes)
        month.day_agent_max = opening.agent_runs_per_day
        month.day_f0_max = {s: spec.records_per_day for s, spec in opening.f0.items()}
        month.day = utc_day(now)
        month.day_agent_runs = month.day_agent_max  # today's runs are never restored
        month.day_f0 = dict(month.day_f0_max)
        month.changed_at = now.isoformat()
        cum_total = sum(f.cap_total for f in chain)
        from_entities = await self._entity_total(key, markers)
        overrun = next(
            (m.overrun_price_version for m in (current, snapped) if m and m.overrun_price_version),
            None,
        )
        covered = 0
        for allocation in Allocation:
            cum = sum(f.caps.get(allocation.value, 0) for f in chain)
            known = max(
                [m.counters(allocation).used() for m in (current, snapped) if m is not None]
                + [from_entities if allocation is Allocation.DEV else 0]
            )
            if known > cum and overrun is None:
                overrun = month.price_version  # a known overrun stays one after write-off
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
        ops += await self._quota_ops(key, opening, latest)
        ops.append(
            Insert(
                f"budgetfile:{key}:{topup.n}",
                self._marker(
                    topup,
                    generation,
                    covered_liability=covered,
                    snapshot_id=latest.id if latest else None,
                    limits=self._limits(month, opening),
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

    async def _entity_total(self, key: str, markers: Mapping[int, Mapping[str, Any]]) -> int:
        """What surviving entities record since the last write-off (review I5).

        The last write-off's covered liability, plus everything charged in its generation
        or later: settled actuals, held maximums, open runs' budgets, and any recorded
        excess of earlier generations. Conservative: it never undercounts.
        """
        last = max((m for n, m in markers.items() if n > 0), key=lambda m: m["n"], default=None)
        base = int(last["covered_liability"]) if last else 0
        since = int(last["generation"]) if last else 0
        open_runs: set[str] = set()
        total = base
        async for versioned in self._store.scan("devrun:"):
            doc = versioned.doc
            current_gen = doc.get("month") == key and int(doc.get("generation", 0)) >= since
            if current_gen and not doc.get("transferred"):
                open_runs.add(versioned.key.removeprefix("devrun:"))
                total += int(doc["budget"])
        async for versioned in self._store.scan("res:"):
            res = Reservation.from_doc(versioned.doc)
            if res.month != key or res.run_id in open_runs:
                continue
            if res.generation < since:
                if res.excess_recorded and res.actual_cost is not None:
                    total += res.actual_cost - res.max_cost
                continue
            if res.state is ResState.SETTLED:
                total += res.actual_cost or 0
            elif res.state is not ResState.RELEASED:
                total += res.max_cost
        return total

    async def _generations(self, key: str) -> Any:
        for prefix in ("res:", "devrun:"):
            async for versioned in self._store.scan(prefix):
                if versioned.doc.get("month") == key:
                    yield int(versioned.doc.get("generation", 0))

    async def _quota_ops(self, key: str, opening: BudgetFile, latest: Snapshot | None) -> list[Op]:
        """Keep a quota only if provable from the snapshot; otherwise exhaust it."""
        ops: list[Op] = []
        for service, spec in opening.f0.items():
            row = quota_row(service, key)
            found = (await self._store.get([row])).get(row)
            snap = latest.entities.get(row) if latest else None
            if found is not None and snap is not None:
                now_q, then_q = Quota.from_doc(found.doc), Quota.from_doc(snap)
                if now_q.used >= then_q.used and now_q.soft_cap == then_q.soft_cap:
                    continue
            quota = Quota(service, key, spec.records_per_month, dict(spec.pre_reserved))
            quota.used = quota.soft_cap
            ops.append(
                Replace(row, quota.to_doc(), found.etag) if found else Insert(row, quota.to_doc())
            )
        return ops

    # --- selftest ---------------------------------------------------------------------

    async def selftest(self, key: str) -> dict[str, str]:
        """The recorded $0 real-table run; never enables a month that was disabled.

        Returns:
            dict[str, str]: What each step showed.
        """
        self._require_owner()
        report: dict[str, str] = {}
        found = (await self._store.get([month_row(key)])).get(month_row(key))
        if found is None:
            raise Refused("no_month")
        was_enabled = Month.from_doc(found.doc).enabled
        if was_enabled:
            attempt = Attempt(AiOperation.EMBEDDINGS, b'{"input":["x"]}')
            async with spend_scope(DirectScope(SELFTEST_PURPOSE)):
                res_id = await self._ledger.reserve(attempt)
            await self._ledger.release(res_id)
            report["reserve_release"] = "ok"
            now = self._ledger.clock()
            await self._set_disabled(key, "selftest", now)
            try:
                async with spend_scope(DirectScope(SELFTEST_PURPOSE)):
                    await self._ledger.reserve(attempt)
                report["disabled_refuses"] = "FAILED"
            except Refused:
                report["disabled_refuses"] = "ok"
            await self.enable(key)
            report["restored"] = "enabled"
        else:
            report["reserve_release"] = "skipped: month disabled at start"
            report["restored"] = "left disabled"
        report["reconcile"] = str(await Runs(self._ledger).reconcile())
        verdict, _ = await check(self._store, self._ledger.snapshots)
        report["compare"] = verdict.status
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
