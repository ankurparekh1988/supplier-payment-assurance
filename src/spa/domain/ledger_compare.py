"""Snapshot comparison: legal transitions and recomputed counters (design §14.2, R161-02).

A comparison is pure. It accepts every legitimate accounting change (``UNKNOWN →
SETTLED``, releases, an authorized write-off's generation change) and reports anything
else: a vanished entity no write-off covers, a state moving backwards, a counter that
disagrees with the entities it sums, or a protected total that went down.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

from spa.domain.ledger import (
    Allocation,
    LimitsRecord,
    Marker,
    Month,
    MonthState,
    Quota,
    Reservation,
    ResState,
    Run,
    limits_row,
    month_limits,
    month_reachable,
    price_rank,
    quota_generation_problem,
    quota_limits,
    reachable,
    run_reachable,
)

Docs = Mapping[str, Mapping[str, Any]]
_OPEN = (ResState.RESERVED, ResState.SENT)
_HELD = (ResState.UNKNOWN, ResState.ARCHIVED_LIABILITY)
_TERMINAL = (ResState.SETTLED, ResState.RELEASED, ResState.ARCHIVED_LIABILITY)
_SET_ONCE = (
    "dispatch_token_hash",
    "request_id",
    "prompt_tokens",
    "completion_tokens",
    "actual_cost",
    "records",
    "excess_recorded",
    "excess_generation",
)
"""Outcome facts: written by one transition, never changed after it."""
_SWITCHED = (
    "enabled",
    "disabled_reason",
    "overrun_price_version",
    "price_version",
    "changed_at",
    "mismatch_seq",
)
"""Month fields that change only with an audited switch (``switch_seq``)."""


@dataclass(frozen=True)
class Comparison:
    """The verdict.

    Attributes:
        status (str): ``OK`` or ``MISMATCH``.
        reasons (tuple[str, ...]): Codes and keys only; never amounts or text.
    """

    status: str
    reasons: tuple[str, ...] = field(default=())


@dataclass(frozen=True)
class _Parsed:
    months: dict[str, Month]
    res: list[Reservation]
    runs: list[Run]
    markers: list[Marker]
    quotas: list[Quota]
    changes: list[LimitsRecord]


def _parse(docs: Docs) -> _Parsed:
    def of(prefix: str) -> list[Mapping[str, Any]]:
        return [d for k, d in docs.items() if k.startswith(prefix)]

    return _Parsed(
        months={d["key"]: Month.from_doc(d) for d in of("month:")},
        res=[Reservation.from_doc(d) for d in of("res:")],
        runs=[Run.from_doc(d) for d in of("devrun:")],
        markers=[Marker.from_doc(d) for d in of("budgetfile:")],
        quotas=[Quota.from_doc(d) for d in of("quota:")],
        changes=[LimitsRecord.from_doc(d) for d in of("limits:")],
    )


def liability(res: Reservation) -> int:
    """What one reservation can cost: its actual once settled, else its maximum."""
    if res.state is ResState.RELEASED:
        return 0
    if res.state is ResState.SETTLED:
        return res.actual_cost or 0
    return res.max_cost


def overran(res: Reservation) -> bool:
    """Whether a settled outcome broke its estimate (L10, L27): the price lock applies."""
    return res.state is ResState.SETTLED and (
        (res.actual_cost or 0) > res.max_cost
        or (res.prompt_tokens or 0) > res.counted_units
        or (res.records or 0) > res.quota_units
    )


def recomputed(month: Month, res: list[Reservation], runs: list[Run]) -> dict[str, int]:
    """The ``dev`` counters the current generation's entities imply."""
    ours = [r for r in res if r.month == month.key and r.generation == month.generation]
    mine = [r for r in runs if r.month == month.key and r.generation == month.generation]
    closed = {r.id for r in mine if r.transferred}
    direct = [r for r in ours if r.run_id is None]
    transferred = [r for r in ours if r.run_id in closed]
    return {
        "direct_open": sum(r.max_cost for r in direct if r.state in _OPEN),
        "unknown": sum(r.max_cost for r in direct + transferred if r.state in _HELD),
        "settled": sum(
            r.actual_cost or 0 for r in direct + transferred if r.state is ResState.SETTLED
        ),
        "encumbered": sum(r.budget for r in mine if not r.transferred),
    }


def earlier_liability(month: Month, res: list[Reservation], runs: list[Run]) -> int:
    """The least that surviving earlier-generation entities prove was spent or held.

    An untransferred run counts at least its budget, or more if its own counters or
    children show more; every other reservation counts on its own.
    """
    old = [r for r in runs if r.month == month.key and r.generation < month.generation]
    open_runs = {r.id: r for r in old if not r.transferred}
    children: dict[str, int] = {}
    total = 0
    for r in res:
        if r.month != month.key or r.generation >= month.generation:
            continue
        if r.run_id in open_runs:
            children[r.run_id] = children.get(r.run_id, 0) + liability(r)
        else:
            total += liability(r)
    for run in open_runs.values():
        total += max(run.budget, run.open + run.unknown + run.settled, children.get(run.id, 0))
    return total


def _run_consistent(run: Run, res: list[Reservation]) -> bool:
    if run.transferred:
        return True
    children = [r for r in res if r.run_id == run.id and r.generation == run.generation]
    return (
        run.open == sum(r.max_cost for r in children if r.state in _OPEN)
        and run.unknown == sum(r.max_cost for r in children if r.state in _HELD)
        and run.settled == sum(r.actual_cost or 0 for r in children if r.state is ResState.SETTLED)
    )


def _written_off_over(month_key: str, generation: int, markers: list[Marker]) -> bool:
    """Whether an authorized write-off took the month past ``generation``."""
    return any(
        m.month == month_key and m.n > 0 and m.generation > generation and m.snapshot_id is not None
        for m in markers
    )


def open_run_excess(month: Month, docs: Docs) -> int:
    """What the month's untransferred runs hold beyond their budgets (not yet on the row)."""
    over = 0
    for key, doc in docs.items():
        if key.startswith("devrun:") and doc.get("month") == month.key:
            run = Run.from_doc(doc)
            if run.generation == month.generation and not run.transferred:
                over += max(0, run.open + run.unknown + run.settled - run.budget)
    return over


def snapshot_liability(previous: Mapping[str, Any] | None, prev: Docs) -> int:
    """A snapshot month's total liability, untransferred run overruns included.

    The same floor binds a write-off and the check of its coverage.
    """
    if previous is None:
        return 0
    month = Month.from_doc(previous)
    return month.total_used() + open_run_excess(month, prev)


def quota_consistent(quota: Quota, res: list[Reservation], *, since: int | None = None) -> bool:
    """Whether a quota row agrees with the reservations it tracks.

    ``reserved`` equals the units still outstanding and ``used`` covers every unit
    consumed, for the reservations from ``since`` (the row's own generation unless the
    caller found that generation unsupported) or later.
    """
    floor = quota.generation if since is None else since
    mine = [
        r
        for r in res
        if r.month == quota.month and r.service == quota.service and r.generation >= floor
    ]
    outstanding = sum(r.quota_units for r in mine if r.state in _OPEN)
    consumed = sum(
        max(r.quota_units, r.records or 0) if r.state is ResState.SETTLED else r.quota_units
        for r in mine
        if r.state in (*_HELD, ResState.SETTLED)
    )
    # A rebuilt row also keeps what its write-off counted, once.
    return quota.reserved == outstanding and quota.used >= quota.written_off + consumed


def outstanding_excess(month: Month, res: list[Reservation]) -> int:
    """Late excess recorded in the month's current generation and not yet folded."""
    return sum(
        (r.actual_cost or 0) - r.max_cost
        for r in res
        if r.month == month.key and r.excess_recorded and r.excess_generation == month.generation
    )


def _covered(
    pdoc: Mapping[str, Any],
    months: Mapping[str, Month],
    markers: list[Marker],
    prev: Docs,
    prev_id: str,
) -> bool:
    """Whether an authorized write-off covers a vanished earlier-generation entity."""
    month_key, generation = pdoc.get("month"), pdoc.get("generation")
    if not isinstance(month_key, str) or not isinstance(generation, int):
        return False
    current = months.get(month_key)
    if current is None or current.generation <= generation:
        return False
    liability_then = snapshot_liability(prev.get(f"month:{month_key}"), prev)
    return any(
        m.month == month_key
        and m.n > 0
        and m.generation > generation
        and m.snapshot_id is not None
        and m.snapshot_id >= prev_id
        and m.covered_liability >= liability_then
        for m in markers
    )


def _month_regressed(old: Month, new: Month) -> str | None:
    if not month_reachable(old.state, new.state) or new.generation < old.generation:
        return "month_state"
    if new.switch_seq < old.switch_seq:
        return "switch_seq"
    if new.switch_seq == old.switch_seq and any(
        getattr(old, name) != getattr(new, name) for name in _SWITCHED
    ):
        return "switch"  # turned back on, or a stop cleared, without an audited switch
    if old.price_version and new.price_version != old.price_version:
        was, now = _rank(old.price_version), _rank(new.price_version)
        if was is None or now is None or now < was:
            return "price_downgrade"
    if old.overrun_price_version and new.overrun_price_version:
        # A newer unresolved overrun is never replaced by an older one.
        was, now = _rank(old.overrun_price_version), _rank(new.overrun_price_version)
        if was is not None and (now is None or now < was):
            return "overrun_downgrade"
    if new.day < old.day:
        return "day"
    if new.day == old.day and new.day_agent_runs < old.day_agent_runs:
        return "day_runs"
    same = new.generation == old.generation
    for allocation in Allocation:
        before, after = old.counters(allocation), new.counters(allocation)
        if after.written_off < before.written_off:
            return "written_off"
        if same and after.settled < before.settled:
            return "settled"
        folded = new.generation > old.generation and (
            after.written_off >= before.written_off + before.late_excess
        )
        if after.late_excess < before.late_excess and not folded:
            return "late_excess"
    return None


def day_use(
    key: str, day: str, res: list[Reservation], runs: list[Run]
) -> tuple[int, dict[str, int]]:
    """What surviving entities prove a month used on ``day``: runs, and F0 records.

    A settled call counts its actual records when more than it reserved.
    """
    runs_today = sum(1 for r in runs if r.month == key and r.day == day)
    records: dict[str, int] = {}
    for r in res:
        if r.month == key and r.service and r.day == day and r.state is not ResState.RELEASED:
            used = max(r.quota_units, r.records or 0) if r.state is ResState.SETTLED else 0
            records[r.service] = records.get(r.service, 0) + max(r.quota_units, used)
    return runs_today, records


def _evidence(month: Month, parsed: _Parsed) -> list[str]:
    """Pinned-day counts, quota commitments and write-offs must cover what entities show."""
    reasons: list[str] = []
    key = month.key
    runs_today, today = day_use(key, month.day, parsed.res, parsed.runs)
    if month.day_agent_runs < runs_today:
        reasons.append(f"day_runs:month:{key}")
    for service, units in today.items():
        if month.day_f0.get(service, 0) < units:
            reasons.append(f"day_records:{service}:month:{key}")
    for quota in (q for q in parsed.quotas if q.month == key):
        rebuilt = quota.generation == 0 or any(
            m.month == key and m.n > 0 and m.generation == quota.generation for m in parsed.markers
        )
        valid = rebuilt and quota_generation_problem(quota, month) is None
        if not valid:
            reasons.append(f"quota_generation:{quota.service}:{key}")
        # An unsupported generation never narrows which usage the row must cover.
        if not quota_consistent(quota, parsed.res, since=None if valid else 0):
            reasons.append(f"quota_records:{quota.service}:{key}")
    dev = month.counters(Allocation.DEV)
    if dev.late_excess != outstanding_excess(month, parsed.res):
        reasons.append(f"late_excess:month:{key}")  # reconciled from the reservations
    earlier = earlier_liability(month, parsed.res, parsed.runs) if month.generation else 0
    if dev.written_off + dev.late_excess < earlier:
        reasons.append(f"written_off:month:{key}")
    return reasons


def _orphans(parsed: _Parsed) -> list[str]:
    """Every run child needs its run row, unless a write-off covers its generation."""
    run_ids = {r.id for r in parsed.runs}
    reasons: list[str] = []
    for r in parsed.res:
        if r.run_id is None or r.run_id in run_ids:
            continue
        month = parsed.months.get(r.month)
        covered = month is not None and r.generation < month.generation
        if not (covered and _written_off_over(r.month, r.generation, parsed.markers)):
            reasons.append(f"orphan:res:{r.id}")
    return reasons


def compare(prev: Docs | None, prev_id: str | None, current: Docs) -> Comparison:
    """Compare the table now against the latest good snapshot.

    Args:
        prev (Docs | None): The latest good snapshot's entities; None for the first.
        prev_id (str | None): Its id.
        current (Docs): Every entity now.

    Returns:
        Comparison: ``OK`` or ``MISMATCH`` with reason codes.
    """
    reasons: list[str] = []
    parsed = _parse(current)
    months, markers = parsed.months, parsed.markers
    for month in months.values():
        if month.state is MonthState.PENDING_OPEN:
            continue
        expected = recomputed(month, parsed.res, parsed.runs)
        dev = month.counters(Allocation.DEV)
        actual = {
            "direct_open": dev.direct_open,
            "unknown": dev.unknown,
            "settled": dev.settled,
            "encumbered": dev.encumbered,
        }
        if expected != actual:
            reasons.append(f"counters:month:{month.key}")
        reasons += _evidence(month, parsed)
    for run in parsed.runs:
        owner = months.get(run.month)
        # A write-off covers an earlier generation's run with its children.
        covered = owner is not None and run.generation < owner.generation
        covered = covered and _written_off_over(run.month, run.generation, markers)
        if not covered and not _run_consistent(run, parsed.res):
            reasons.append(f"counters:devrun:{run.id}")
    reasons += _orphans(parsed)
    reasons += _limits(months, markers, parsed.changes, current)
    reasons += _marker_gaps(markers)
    for key in sorted({c.month for c in parsed.changes} | _audited_months(current)):
        owner = months.get(key)
        _, problems = owner_changes(
            key, owner.generation if owner else None, parsed.changes, markers, current
        )
        reasons += problems
    if prev is not None and prev_id is not None:
        for key, pdoc in prev.items():
            cdoc = current.get(key)
            if cdoc is None:
                # A marker or limits record is never covered: they are the limits' source.
                if key.startswith(("budgetfile:", "limits:")) or not _covered(
                    pdoc, months, markers, prev, prev_id
                ):
                    reasons.append(f"vanished:{key}")
                continue
            if problem := _regressed(key, pdoc, cdoc):
                reasons.append(f"{problem}:{key}")
            elif key.startswith("month:") and not _price_change_audited(pdoc, cdoc, current):
                reasons.append(f"price_unaudited:{key}")
    return Comparison("MISMATCH" if reasons else "OK", tuple(reasons))


_SWITCHES = ("open_month", "disable", "write_off", "enable", "close_month", "reprice")


def _limits(
    months: Mapping[str, Month],
    markers: list[Marker],
    changes: list[LimitsRecord],
    current: Docs,
) -> list[str]:
    """Caps, limits and the on switch must match the limits' source and owner audits.

    The source is the owner's latest limits record in the month's generation, else the
    latest budget-file marker.
    """
    reasons: list[str] = []
    for key, month in months.items():
        if month.state is MonthState.PENDING_OPEN:
            continue  # an unpriced placeholder is never ranked
        if _rank(month.price_version) is None:
            reasons.append(f"price_unknown:month:{key}")  # from its first observation
            continue
        chain = sorted((m for m in markers if m.month == key), key=lambda m: m.n)
        if not chain or not chain[-1].limits:
            reasons.append(f"no_marker:month:{key}")
            continue
        # The owner's latest limits change in this generation, else the latest marker.
        mine = [c for c in changes if c.month == key and c.generation == month.generation]
        expected = max(mine, key=lambda c: c.seq).limits if mine else chain[-1].limits
        actual = month_limits(month)
        if actual != {name: expected.get(name) for name in actual}:
            reasons.append(f"limits:month:{key}")
        for service, wanted in expected.get("quotas", {}).items():
            doc = current.get(f"quota:{service}:{key}")
            held = quota_limits(Quota.from_doc(doc)) if doc is not None else wanted
            if any(held.get(name) != value for name, value in wanted.items()):
                reasons.append(f"limits:quota:{service}:{key}")
        latest = [
            d
            for k, d in current.items()
            if k.startswith("audit:")
            and d.get("month") == key
            and d.get("action") in _SWITCHES
            and d.get("detail", {}).get("seq") == month.switch_seq
        ]
        if len(latest) != 1:
            reasons.append(f"switch:month:{key}")
        last_enable = latest[0] if len(latest) == 1 and latest[0]["action"] == "enable" else None
        if month.enabled and last_enable is None:
            reasons.append(f"enable:month:{key}")
        reasons += _price_problems(key, month, expected.get("price_version"), current)
    return reasons


def _audited_months(docs: Docs) -> set[str]:
    return {
        str(d.get("month"))
        for k, d in docs.items()
        if k.startswith("audit:") and d.get("action") == "set_limits"
    }


def _agrees(held: object, wanted: Mapping[str, Any]) -> bool:
    """Whether ``held`` has every limit ``wanted`` names (older records name fewer)."""
    if not isinstance(held, Mapping):
        return False
    for name, value in wanted.items():
        if name == "price_version":
            continue  # a reprice moves it between changes; checked on its own
        if name == "quotas":
            quotas = held.get("quotas")
            if not isinstance(quotas, Mapping) or not all(
                _agrees(quotas.get(service), limits) for service, limits in value.items()
            ):
                return False
        elif held.get(name) != value:
            return False
    return True


def owner_changes(
    key: str,
    generation: int | None,
    changes: list[LimitsRecord],
    markers: list[Marker],
    docs: Docs,
) -> tuple[list[LimitsRecord], list[str]]:
    """A month's limits records that their owner audits prove, and every failure.

    Records and owner ``set_limits`` audits pair one to one by sequence, and sequences
    run 1..n. An audit is the owner's when it names whoever opened the month, and it
    records the limits before (the generation's previous record, else its marker) and
    after. An audit whose record is gone counts only when a later write-off covers it.

    Args:
        key (str): The month.
        generation (int | None): The month row's generation, if the row exists.
        changes (list[LimitsRecord]): Every limits record.
        markers (list[Marker]): Every budget-file marker.
        docs (Docs): Every entity, for the audits.

    Returns:
        tuple[list[LimitsRecord], list[str]]: The proven records, and reason codes.
    """
    owners = {
        d.get("who")
        for k, d in docs.items()
        if k.startswith("audit:") and d.get("action") == "open_month" and d.get("month") == key
    }
    audits: dict[int, list[Mapping[str, Any]]] = {}
    for k, d in docs.items():
        if k.startswith("audit:") and d.get("action") == "set_limits" and d.get("month") == key:
            audits.setdefault(int(d.get("detail", {}).get("seq", 0)), []).append(d)
    records = sorted((c for c in changes if c.month == key), key=lambda c: c.seq)
    proven: list[LimitsRecord] = []
    reasons: list[str] = []
    for record in records:
        found = audits.get(record.seq, [])
        detail = found[0].get("detail", {}) if len(found) == 1 else {}
        earlier = [r for r in records if r.generation == record.generation and r.seq < record.seq]
        source = [m for m in markers if m.month == key and m.generation == record.generation]
        before = (
            earlier[-1].limits
            if earlier
            else max(source, key=lambda m: m.n).limits
            if source
            else None
        )
        if (
            len(found) == 1
            and found[0].get("who") in owners
            and detail.get("after") == record.limits
            and detail.get("generation") == record.generation
            and before is not None
            and _agrees(detail.get("before"), before)
        ):
            proven.append(record)
        else:
            reasons.append(f"limits_audit:{limits_row(key, record.seq)}")
    held = {r.seq for r in records}
    for seq, found in sorted(audits.items()):
        if seq in held:
            continue
        lost = int(found[0].get("detail", {}).get("generation", -1)) if len(found) == 1 else -1
        if len(found) != 1 or generation is None or not 0 <= lost < generation:
            reasons.append(f"limits_audit:{limits_row(key, seq)}")
    if sorted(held | set(audits)) != list(range(1, len(held | set(audits)) + 1)):
        reasons.append(f"limits_gap:month:{key}")
    return proven, reasons


def proven_limits(key: str, generation: int, docs: Docs) -> dict[str, Any] | None:
    """The limits ``docs`` prove for a generation: its owner's latest change, else its marker.

    A write-off carries these into the next generation; nothing ``docs`` does not prove
    (a record without its audit, or written after the snapshot) ever raises them.
    """
    changes = [LimitsRecord.from_doc(d) for k, d in docs.items() if k.startswith("limits:")]
    markers = [Marker.from_doc(d) for k, d in docs.items() if k.startswith("budgetfile:")]
    proven, _ = owner_changes(key, generation, changes, markers, docs)
    mine = [r for r in proven if r.generation == generation]
    if mine:
        return max(mine, key=lambda r: r.seq).limits
    source = [m for m in markers if m.month == key and m.generation == generation and m.limits]
    return max(source, key=lambda m: m.n).limits if source else None


def _marker_gaps(markers: list[Marker]) -> list[str]:
    """Each month's markers run 0..n with none missing: the chain is the limits' source."""
    numbers: dict[str, list[int]] = {}
    for marker in markers:
        numbers.setdefault(marker.month, []).append(marker.n)
    return [
        f"marker_gap:month:{key}"
        for key, ns in sorted(numbers.items())
        if sorted(ns) != list(range(len(ns)))
    ]


def _rank(version: object) -> int | None:
    try:
        return price_rank(str(version))
    except KeyError:
        return None


def _price_problems(key: str, month: Month, opened: object, current: Docs) -> list[str]:
    """A priced month names a known version: its chain's, or its latest ``reprice``.

    Versions only move forward, so the highest of the marker chain's version and every
    ``reprice`` target is the one the month must hold, whatever switches came later.
    """
    targets = [opened] + [
        d.get("detail", {}).get("to")
        for k, d in current.items()
        if k.startswith("audit:") and d.get("month") == key and d.get("action") == "reprice"
    ]
    if any(_rank(v) is None for v in targets):
        return [f"price_unknown:month:{key}"]
    if month.overrun_price_version is not None and _rank(month.overrun_price_version) is None:
        return [f"price_unknown:month:{key}"]
    expected = max(targets, key=lambda v: _rank(v) or 0)
    return [] if month.price_version == expected else [f"price_version:month:{key}"]


def _price_change_audited(old: Mapping[str, Any], new: Mapping[str, Any], current: Docs) -> bool:
    """A priced month's version changed only through a ``reprice`` of exactly that step.

    An unpriced placeholder becoming priced is an opening or a write-off, which the
    marker chain checks; a write-off may also carry a recovered version forward.
    """
    before, after = old.get("price_version") or "", new.get("price_version") or ""
    if not before or before == after or new.get("generation", 0) != old.get("generation", 0):
        return True
    low, high = int(old.get("switch_seq", 0)), int(new.get("switch_seq", 0))
    return any(
        k.startswith("audit:")
        and d.get("month") == new.get("key")
        and d.get("action") == "reprice"
        and (d.get("detail", {}).get("from"), d.get("detail", {}).get("to")) == (before, after)
        and low < int(d.get("detail", {}).get("seq", 0)) <= high
        for k, d in current.items()
    )


def _regressed(key: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> str | None:
    if key.startswith("month:"):
        return _month_regressed(Month.from_doc(old), Month.from_doc(new))
    if key.startswith("res:"):
        before, after = Reservation.from_doc(old), Reservation.from_doc(new)
        if before.state in _TERMINAL and before.state is after.state:
            return None if dict(old) == dict(new) else "res_changed"  # terminal facts
        moving = (*_SET_ONCE, "state", "operation_location")
        fixed = {k: v for k, v in old.items() if k not in moving}
        if any(new.get(k) != v for k, v in fixed.items()):
            return "res_changed"
        if any(old.get(k) not in (None, False) and new.get(k) != old.get(k) for k in _SET_ONCE):
            return "res_changed"
        return None if reachable(before.state, after.state) else "res_state"
    if key.startswith("devrun:"):
        before_run, after_run = Run.from_doc(old), Run.from_doc(new)
        if after_run.budget != before_run.budget or after_run.tenant != before_run.tenant:
            return "run_changed"
        if before_run.transferred and dict(old) != dict(new):
            return "run_changed"
        return None if run_reachable(before_run.state, after_run.state) else "run_state"
    if key.startswith("quota:"):
        before_q, after_q = Quota.from_doc(old), Quota.from_doc(new)
        if after_q.generation < before_q.generation:
            return "quota_generation"
        return "quota_used" if after_q.used < before_q.used else None
    if key.startswith(("budgetfile:", "audit:", "limits:")):
        return None if dict(old) == dict(new) else "immutable"
    return None
