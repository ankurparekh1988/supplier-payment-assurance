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
    Marker,
    Month,
    MonthState,
    Quota,
    Reservation,
    ResState,
    Run,
    month_limits,
    month_reachable,
    reachable,
    run_reachable,
)

Docs = Mapping[str, Mapping[str, Any]]
_OPEN = (ResState.RESERVED, ResState.SENT)
_HELD = (ResState.UNKNOWN, ResState.ARCHIVED_LIABILITY)


@dataclass(frozen=True)
class Comparison:
    """The verdict.

    Attributes:
        status (str): ``OK`` or ``MISMATCH``.
        reasons (tuple[str, ...]): Codes and keys only; never amounts or text.
    """

    status: str
    reasons: tuple[str, ...] = field(default=())


def _parse(docs: Docs) -> tuple[dict[str, Month], list[Reservation], list[Run], list[Marker]]:
    months = {d["key"]: Month.from_doc(d) for k, d in docs.items() if k.startswith("month:")}
    res = [Reservation.from_doc(d) for k, d in docs.items() if k.startswith("res:")]
    runs = [Run.from_doc(d) for k, d in docs.items() if k.startswith("devrun:")]
    markers = [Marker.from_doc(d) for k, d in docs.items() if k.startswith("budgetfile:")]
    return months, res, runs, markers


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


def _run_consistent(run: Run, res: list[Reservation]) -> bool:
    if run.transferred:
        return True
    children = [r for r in res if r.run_id == run.id and r.generation == run.generation]
    return (
        run.open == sum(r.max_cost for r in children if r.state in _OPEN)
        and run.unknown == sum(r.max_cost for r in children if r.state in _HELD)
        and run.settled == sum(r.actual_cost or 0 for r in children if r.state is ResState.SETTLED)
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
    previous = prev.get(f"month:{month_key}")
    if current is None or current.generation <= generation:
        return False
    liability = Month.from_doc(previous).total_used() if previous else 0
    return any(
        m.month == month_key
        and m.n > 0
        and m.generation > generation
        and m.snapshot_id is not None
        and m.snapshot_id >= prev_id
        and m.covered_liability >= liability
        for m in markers
    )


def _month_regressed(old: Month, new: Month) -> str | None:
    if not month_reachable(old.state, new.state) or new.generation < old.generation:
        return "month_state"
    if new.switch_seq < old.switch_seq:
        return "switch_seq"
    for allocation in Allocation:
        before, after = old.counters(allocation), new.counters(allocation)
        if after.written_off < before.written_off:
            return "written_off"
        folded = new.generation > old.generation and (
            after.written_off >= before.written_off + before.late_excess
        )
        if after.late_excess < before.late_excess and not folded:
            return "late_excess"
    return None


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
    months, res, runs, markers = _parse(current)
    for month in months.values():
        if month.state is MonthState.PENDING_OPEN:
            continue
        expected = recomputed(month, res, runs)
        dev = month.counters(Allocation.DEV)
        actual = {
            "direct_open": dev.direct_open,
            "unknown": dev.unknown,
            "settled": dev.settled,
            "encumbered": dev.encumbered,
        }
        if expected != actual:
            reasons.append(f"counters:month:{month.key}")
    reasons += [f"counters:devrun:{r.id}" for r in runs if not _run_consistent(r, res)]
    reasons += _limits(months, markers, current)
    if prev is not None and prev_id is not None:
        for key, pdoc in prev.items():
            cdoc = current.get(key)
            if cdoc is None:
                # A budget marker is never covered: the chain is the source of the limits.
                if key.startswith("budgetfile:") or not _covered(
                    pdoc, months, markers, prev, prev_id
                ):
                    reasons.append(f"vanished:{key}")
                continue
            if problem := _regressed(key, pdoc, cdoc):
                reasons.append(f"{problem}:{key}")
    return Comparison("MISMATCH" if reasons else "OK", tuple(reasons))


_SWITCHES = ("open_month", "disable", "write_off", "enable")


def _limits(months: Mapping[str, Month], markers: list[Marker], current: Docs) -> list[str]:
    """Caps, limits and the on switch must match the marker chain and owner audits."""
    reasons: list[str] = []
    for key, month in months.items():
        if month.state is MonthState.PENDING_OPEN:
            continue
        chain = sorted((m for m in markers if m.month == key), key=lambda m: m.n)
        if not chain or not chain[-1].limits:
            reasons.append(f"no_marker:month:{key}")
            continue
        expected = chain[-1].limits
        actual = month_limits(month)
        if actual != {name: expected.get(name) for name in actual}:
            reasons.append(f"limits:month:{key}")
        for service, quota_limits in expected.get("quotas", {}).items():
            doc = current.get(f"quota:{service}:{key}")
            if doc is not None and (doc.get("soft_cap"), doc.get("pre_reserved")) != (
                quota_limits["soft_cap"],
                quota_limits["pre_reserved"],
            ):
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
        enabled_version = (last_enable or {}).get("detail", {}).get("price_version")
        if month.price_version not in (expected.get("price_version"), enabled_version):
            reasons.append(f"price_version:month:{key}")
    return reasons


def _regressed(key: str, old: Mapping[str, Any], new: Mapping[str, Any]) -> str | None:
    if key.startswith("month:"):
        return _month_regressed(Month.from_doc(old), Month.from_doc(new))
    if key.startswith("res:"):
        before, after = Reservation.from_doc(old), Reservation.from_doc(new)
        same = {
            k: v
            for k, v in old.items()
            if k
            not in (
                "state",
                "dispatch_token_hash",
                "request_id",
                "prompt_tokens",
                "completion_tokens",
                "actual_cost",
                "operation_location",
                "excess_recorded",
            )
        }
        if any(new.get(k) != v for k, v in same.items()):
            return "res_changed"
        return None if reachable(before.state, after.state) else "res_state"
    if key.startswith("devrun:"):
        before_run, after_run = Run.from_doc(old), Run.from_doc(new)
        if after_run.budget != before_run.budget or after_run.tenant != before_run.tenant:
            return "run_changed"
        return None if run_reachable(before_run.state, after_run.state) else "run_state"
    if key.startswith("quota:"):
        before_q, after_q = Quota.from_doc(old), Quota.from_doc(new)
        return "quota_used" if after_q.used < before_q.used else None
    if key.startswith(("budgetfile:", "audit:")):
        return None if dict(old) == dict(new) else "immutable"
    return None
