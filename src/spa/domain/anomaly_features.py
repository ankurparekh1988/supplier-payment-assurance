"""Past-only, supplier-relative anomaly features, ``feat/2`` (SPA-34).

Each positive payment of a target month is described against its supplier's earlier
history as published by that month, the same history ``anom/1`` reads: a later
publication or a later amount never changes an earlier feature. Every feature is relative
to the supplier's own rhythm, so a day or a gap that is common across suppliers can still
stand out for this one. Short or gapped history is an unscored reason, never a low score.
Pure and deterministic.
"""

from __future__ import annotations

import itertools
import math
import statistics
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup

FEATURE_VERSION: Final = "feat/2"
SD_FLOOR: Final = 0.1
BURST_DAYS: Final = 7
MONTH_CYCLE: Final = 31
MIN_INTERVAL: Final = 1
"""With fewer than two distinct payment dates there is no interval; the ratio uses 1 day,
the finest a date resolves, so it stays defined and finite."""


class MixedTenantsError(ValueError):
    """Features are tenant-scoped: one call reads one tenant's rows."""


class Unscored(StrEnum):
    """Why a payment has no features."""

    INSUFFICIENT_HISTORY = "INSUFFICIENT_HISTORY"
    HISTORY_GAP = "HISTORY_GAP"


@dataclass(frozen=True, slots=True)
class Payment:
    """A resolved row and the tenant it belongs to.

    Attributes:
        tenant (UUID): The tenant.
        row (dup.Row): The row.
    """

    tenant: UUID
    row: dup.Row


@dataclass(frozen=True, slots=True)
class Features:
    """One payment's features.

    Attributes:
        log_amount_z (float): Log amount against the history's log amounts.
        gap_ratio (float): ``log1p`` of the days since the latest history payment over the
            median interval between the history's distinct payment dates (1 day when it
            has fewer than two).
        day_distance (int): Days from its day of month to the nearest history day, around
            a 31-day cycle.
        burst_ratio (float): ``log1p`` of the history's distinct payment dates in the 7 days
            before it over the count its distinct dates' rate expects in 7 days.
        log_history_length (float): Log of the history payments.
    """

    log_amount_z: float
    gap_ratio: float
    day_distance: int
    burst_ratio: float
    log_history_length: float

    def vector(self) -> tuple[float, ...]:
        """Return the features in fixed order, for the model.

        Returns:
            tuple[float, ...]: The five values.
        """
        return tuple(
            float(v)
            for v in (
                self.log_amount_z,
                self.gap_ratio,
                self.day_distance,
                self.burst_ratio,
                self.log_history_length,
            )
        )


def cycle_distance(a: int, b: int) -> int:
    """Return the days between two days of the month, around a 31-day cycle.

    Args:
        a (int): A day of the month.
        b (int): Another.

    Returns:
        int: 0 to 15; the 31st and the 2nd are 2 days apart.
    """
    d = abs(a - b)
    return min(d, MONTH_CYCLE - d)


def median_interval(history: Sequence[dup.Row]) -> float:
    """Return the median days between a history's consecutive distinct payment dates.

    A batch paid on one day is one payment date, so it never shortens the interval.

    Args:
        history (Sequence[dup.Row]): A supplier's history.

    Returns:
        float: The median interval, or 1 day with fewer than two distinct dates.
    """
    dates = sorted({r.date for r in history})
    intervals = [(b - a).days for a, b in itertools.pairwise(dates)]
    return float(statistics.median(intervals)) if intervals else float(MIN_INTERVAL)


def _describe(row: dup.Row, found: list[dup.Row]) -> Features:
    logs = [math.log(r.amount) for r in found]
    mean = math.fsum(logs) / len(logs)
    spread = math.sqrt(math.fsum((x - mean) ** 2 for x in logs) / len(logs))
    # Timing reads distinct dates, so a batch paid on one day is one payment date.
    dates = sorted({r.date for r in found})
    interval = median_interval(found)
    recent = row.date - timedelta(days=BURST_DAYS)
    # The history spans the 92 days before the row, so this is its date rate over 7 days.
    expected = len(dates) * BURST_DAYS / anom.HISTORY_DAYS
    return Features(
        log_amount_z=(math.log(row.amount) - mean) / max(spread, SD_FLOOR),
        gap_ratio=math.log1p((row.date - dates[-1]).days / interval),
        day_distance=min(cycle_distance(row.date.day, d.day) for d in dates),
        burst_ratio=math.log1p(sum(1 for d in dates if d >= recent) / expected),
        log_history_length=math.log(len(found)),
    )


def features(
    policy: dup.SourcePolicy,
    rows: Sequence[Payment],
    slots: Sequence[dup.Slot],
    as_of: date,
) -> dict[UUID, Features | Unscored]:
    """Describe every positive payment published in ``as_of``.

    Args:
        policy (dup.SourcePolicy): The source policy.
        rows (Sequence[Payment]): One tenant's resolved rows of the read slots.
        slots (Sequence[dup.Slot]): The read slots and their states.
        as_of (date): The target month's first day.

    Returns:
        dict[UUID, Features | Unscored]: Per payment, in canonical order.

    Raises:
        MixedTenantsError: The rows belong to more than one tenant.
    """
    if len({p.tenant for p in rows}) > 1:
        raise MixedTenantsError
    states = {s.period: s.state for s in slots}
    ordered = sorted((p.row for p in rows), key=lambda r: r.order)
    grouped: dict[UUID, list[dup.Row]] = defaultdict(list)
    for r in ordered:
        grouped[r.supplier].append(r)
    index = {k: anom.SupplierRows(v) for k, v in grouped.items()}
    out: dict[UUID, Features | Unscored] = {}
    for r in ordered:
        if r.period != as_of or r.amount <= 0:
            continue
        found = anom.history(policy, states, index[r.supplier], r, as_of)
        if isinstance(found, tuple):
            short = found[0] is anom.Gap.INSUFFICIENT_HISTORY
            out[r.id] = Unscored.INSUFFICIENT_HISTORY if short else Unscored.HISTORY_GAP
        else:
            out[r.id] = _describe(r, found)
    return out
