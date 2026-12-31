"""Past-only anomaly features, ``feat/1`` (SPA-34).

Each positive payment of a target month is described against its supplier's earlier
history as published by that month, the same history ``anom/1`` reads: a later
publication or a later amount never changes an earlier feature. Short or gapped history
is an unscored reason, never a low score. Pure and deterministic.
"""

from __future__ import annotations

import bisect
import math
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from enum import StrEnum
from typing import Final
from uuid import UUID

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup

FEATURE_VERSION: Final = "feat/1"
SD_FLOOR: Final = 0.1
PRIOR_DAYS: Final = 30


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
        days_since_previous (int): Days after the latest history payment.
        count_prior_30 (int): History payments in the 30 days before it.
        day_of_month (int): Its day of month.
        history_length (int): History payments.
    """

    log_amount_z: float
    days_since_previous: int
    count_prior_30: int
    day_of_month: int
    history_length: int

    def vector(self) -> tuple[float, ...]:
        """Return the features in fixed order, for the model.

        Returns:
            tuple[float, ...]: The five values.
        """
        return (
            self.log_amount_z,
            float(self.days_since_previous),
            float(self.count_prior_30),
            float(self.day_of_month),
            float(self.history_length),
        )


def _describe(row: dup.Row, found: list[dup.Row]) -> Features:
    logs = [math.log(r.amount) for r in found]
    mean = math.fsum(logs) / len(logs)
    spread = math.sqrt(math.fsum((x - mean) ** 2 for x in logs) / len(logs))
    prior = row.date - timedelta(days=PRIOR_DAYS)
    return Features(
        log_amount_z=(math.log(row.amount) - mean) / max(spread, SD_FLOOR),
        days_since_previous=(row.date - found[-1].date).days,
        count_prior_30=sum(1 for r in found if r.date >= prior),
        day_of_month=row.date.day,
        history_length=len(found),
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
    grouped: dict[UUID, list[dup.Row]] = defaultdict(list)
    for r in sorted((p.row for p in rows), key=lambda r: r.order):
        grouped[r.supplier].append(r)
    out: dict[UUID, Features | Unscored] = {}
    for supplier_rows in grouped.values():
        keys = [r.order for r in supplier_rows]
        for i, r in enumerate(supplier_rows):
            if r.period != as_of or r.amount <= 0:
                continue
            covered = dup.aligned(policy, r) and all(
                states.get(m) is dup.SlotState.CURRENT_RESOLVED
                for m in anom.history_slots(policy, r, as_of)
            )
            if not covered:
                out[r.id] = Unscored.HISTORY_GAP
                continue
            start = r.date - timedelta(days=anom.HISTORY_DAYS)
            earlier = supplier_rows[bisect.bisect_left(keys, (start,)) : i]
            found = [h for h in earlier if h.amount > 0 and h.period <= as_of]
            if len(found) < anom.MIN_HISTORY:
                out[r.id] = Unscored.INSUFFICIENT_HISTORY
            else:
                out[r.id] = _describe(r, found)
    order = {r.id: r.order for p in rows if (r := p.row).id in out}
    return dict(sorted(out.items(), key=lambda kv: order[kv[0]]))
