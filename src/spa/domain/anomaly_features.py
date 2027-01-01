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
"""A same-day history has a median interval of 0 days; the ratio uses 1, the finest a date
resolves, so it stays defined and finite."""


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
        gap_ratio (float): Days since the latest history payment over the history's
            median interval (at least 1 day).
        day_distance (int): Days from its day of month to the nearest history day, around
            a 31-day cycle.
        burst_ratio (float): History payments in the 7 days before it over the count the
            history's rate expects in 7 days.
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


def _cycle_distance(a: int, b: int) -> int:
    d = abs(a - b)
    return min(d, MONTH_CYCLE - d)


def _describe(row: dup.Row, found: list[dup.Row]) -> Features:
    logs = [math.log(r.amount) for r in found]
    mean = math.fsum(logs) / len(logs)
    spread = math.sqrt(math.fsum((x - mean) ** 2 for x in logs) / len(logs))
    intervals = [(b.date - a.date).days for a, b in itertools.pairwise(found)]
    interval = max(statistics.median(intervals), MIN_INTERVAL)
    recent = row.date - timedelta(days=BURST_DAYS)
    # The history spans the 92 days before the row, so this is its rate over 7 days.
    expected = len(found) * BURST_DAYS / anom.HISTORY_DAYS
    return Features(
        log_amount_z=(math.log(row.amount) - mean) / max(spread, SD_FLOOR),
        gap_ratio=(row.date - found[-1].date).days / interval,
        day_distance=min(_cycle_distance(row.date.day, r.date.day) for r in found),
        burst_ratio=sum(1 for r in found if r.date >= recent) / expected,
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
