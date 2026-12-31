"""The planted evaluation set: supplier thirds, split months and pattern families (SPA-35).

Each split differs from the others in its month, its suppliers and its pattern families.
Planted rows exist only in memory, in their own split's month, on a supplier of that
split's third; real rows are never labelled. Everything here is a pure function of the
data and the frozen spec, so the same inputs give the same set.
"""

from __future__ import annotations

import hashlib
import itertools
import random
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from statistics import median
from typing import Final
from uuid import UUID, uuid5

from spa.domain import anomalies as anom
from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment

SPLITS: Final = ("development", "validation", "test")
_NS: Final = UUID("2f7a1c52-0b8e-4d0e-9a51-6c1f3e5d8b20")
_RECORD_BASE: Final = 900_000_000
_CENT: Final = Decimal("0.01")
_PRIORITY: Final = (
    "MONTH_END_USUAL_DAY",
    "EARLY_REPEAT",
    "ON_CYCLE",
    "UNUSUAL_DAY",
    "BURST",
    "AMOUNT_SPIKE",
)
"""Planting order: the families that fewest suppliers can hold go first."""
_UNUSUAL_DAYS: Final = 4
"""An unusual day is at least this many days of the month from every history payment's."""


class PlantingError(ValueError):
    """The data cannot hold the declared planted set; the comparison is unavailable."""


class Label(StrEnum):
    """A planted row's label. Real rows have none and are never negatives."""

    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"
    COMPANION = "COMPANION"
    """A burst's earlier planted payment: neither label, and never eligible."""


@dataclass(frozen=True, slots=True)
class Plant:
    """One planted row's label.

    Attributes:
        label (Label): Its label.
        family (str): The pattern family or negative kind.
    """

    label: Label
    family: str


@dataclass(frozen=True, slots=True)
class Family:
    """A declared family of a split.

    Attributes:
        name (str): The family.
        label (Label): POSITIVE or NEGATIVE.
        count (int): Labelled rows to plant.
    """

    name: str
    label: Label
    count: int


@dataclass(frozen=True, slots=True)
class Split:
    """One split of the frozen spec.

    Attributes:
        name (str): development, validation or test.
        month (date): Its month's first day.
        seed (int): Its planting seed.
        families (tuple[Family, ...]): Its declared families, in order.
    """

    name: str
    month: date
    seed: int
    families: tuple[Family, ...]


def allocate(suppliers: Iterable[UUID], salt: str) -> dict[str, frozenset[UUID]]:
    """Partition suppliers into three disjoint thirds by hash.

    Args:
        suppliers (Iterable[UUID]): Every supplier.
        salt (str): The frozen spec's salt.

    Returns:
        dict[str, frozenset[UUID]]: The thirds, by split name.
    """
    thirds: dict[str, set[UUID]] = {name: set() for name in SPLITS}
    for s in set(suppliers):
        digest = hashlib.sha256(f"{salt}:{s}".encode("ascii")).digest()
        thirds[SPLITS[int.from_bytes(digest[:8], "big") % 3]].add(s)
    return {name: frozenset(v) for name, v in thirds.items()}


def targets(
    rows: Sequence[Payment], split: Split, allocation: Mapping[str, frozenset[UUID]]
) -> list[UUID]:
    """Return the split's target rows: its month and supplier third only.

    Planted and unlabelled background rows alike; features still read each supplier's own
    earlier history from any month.

    Args:
        rows (Sequence[Payment]): The rows, planted ones included.
        split (Split): The split.
        allocation (Mapping[str, frozenset[UUID]]): The thirds.

    Returns:
        list[UUID]: Positive rows published in the split's month, canonical order.
    """
    own = allocation[split.name]
    chosen = [
        p.row
        for p in rows
        if p.row.period == split.month and p.row.amount > 0 and p.row.supplier in own
    ]
    return [r.id for r in sorted(chosen, key=lambda r: r.order)]


# --- Planting -----------------------------------------------------------------------------


class _Host:
    """One supplier's positive rows published by the split month, in canonical order."""

    def __init__(self, supplier: UUID, rows: list[dup.Row]) -> None:
        self.supplier = supplier
        self.rows = rows

    def history(self, day: date) -> list[dup.Row]:
        """The rows ``feat/1`` and ``anom/1`` would read for a payment dated ``day``."""
        start = day - timedelta(days=anom.HISTORY_DAYS)
        return [r for r in self.rows if start <= r.date < day]

    def next_after(self, day: date) -> date | None:
        later = [r.date for r in self.rows if r.date >= day]
        return min(later) if later else None


def _amount(value: Decimal | float) -> Decimal:
    return Decimal(str(value)).quantize(_CENT, rounding=ROUND_HALF_EVEN)


def _median_amount(history: list[dup.Row]) -> Decimal:
    return Decimal(median([r.amount for r in history]))


def _cycle(history: list[dup.Row]) -> float:
    return float(median([(b.date - a.date).days for a, b in itertools.pairwise(history)]))


def _usual_day(history: list[dup.Row]) -> int:
    counts: dict[int, int] = defaultdict(int)
    for r in history:
        counts[r.date.day] += 1
    return min(counts, key=lambda d: (-counts[d], d))


class _Planter:
    def __init__(
        self, rows: Sequence[Payment], split: Split, own: frozenset[UUID], tenant: UUID
    ) -> None:
        self.split, self.tenant = split, tenant
        self.rng = random.Random(split.seed)  # noqa: S311 - a reproducible plant, not a secret
        self.first = split.month
        self.last = dup.month_end(split.month)
        grouped: dict[UUID, list[dup.Row]] = defaultdict(list)
        for p in sorted(rows, key=lambda p: p.row.order):
            r = p.row
            if r.supplier in own and r.amount > 0 and r.period <= split.month:
                grouped[r.supplier].append(r)
        self.hosts = [_Host(s, grouped[s]) for s in sorted(grouped, key=str)]
        self.rng.shuffle(self.hosts)
        self.used: set[UUID] = set()
        self.made: list[tuple[dup.Row, Plant]] = []

    def _row(self, host: _Host, day: date, amount: Decimal) -> dup.Row:
        n = len(self.made)
        return dup.Row(
            id=uuid5(_NS, f"{self.split.name}:{n}"),
            manifest_id=uuid5(_NS, f"{self.split.name}:manifest"),
            period=self.split.month,
            record=_RECORD_BASE + n,
            date=day,
            amount=amount,
            reference=None,
            expense=None,
            supplier=host.supplier,
        )

    def _add(self, host: _Host, day: date, amount: Decimal, plant: Plant) -> None:
        self.made.append((self._row(host, day, amount), plant))

    def _days(self, low: int = 2, high: int = 28) -> list[date]:
        days = [self.first + timedelta(days=d - 1) for d in range(low, high + 1)]
        self.rng.shuffle(days)
        return days

    def _try(self, host: _Host, family: Family) -> bool:
        """Plant one row of ``family`` on ``host`` if its history allows it."""
        plant = Plant(family.label, family.name)
        for day in self._days(8 if family.name == "BURST" else 2):
            history = host.history(day)
            if len(history) < anom.MIN_HISTORY:
                continue
            m = _median_amount(history)
            last = history[-1].date
            # The plant must be the supplier's next payment after its history, so nothing
            # real sits between them and the pattern is what the features see.
            following = host.next_after(last + timedelta(days=1))
            if following is not None and following <= day:
                continue
            if family.name == "AMOUNT_SPIKE":
                self._add(host, day, _amount(m * Decimal(self.rng.uniform(2.5, 4.9))), plant)
                return True
            if family.name in ("EARLY_REPEAT", "ON_CYCLE"):
                g = _cycle(history)
                since = (day - last).days
                fits = (
                    g / 4 < since <= g / 2
                    if family.name == "EARLY_REPEAT"
                    else round(g) == since and g >= 7
                )
                if fits:
                    self._add(host, day, _amount(m * Decimal(self.rng.uniform(0.95, 1.05))), plant)
                    return True
                continue
            if family.name == "BURST":
                if (day - last).days < 7:
                    continue
                first, second = sorted(self.rng.sample(range(1, 7), 2), reverse=True)
                for back in (first, second):
                    amount = _amount(m * Decimal(self.rng.uniform(0.8, 1.2)))
                    self._add(
                        host,
                        day - timedelta(days=back),
                        amount,
                        Plant(Label.COMPANION, family.name),
                    )
                self._add(host, day, _amount(m * Decimal(self.rng.uniform(0.8, 1.2))), plant)
                return True
            if family.name == "UNUSUAL_DAY":
                seen = {r.date.day for r in history}
                if min(abs(day.day - d) for d in seen) >= _UNUSUAL_DAYS:
                    self._add(host, day, _amount(m * Decimal(self.rng.uniform(1.0, 1.5))), plant)
                    return True
                continue
            if family.name == "MONTH_END_USUAL_DAY":
                usual = _usual_day(history)
                if usual >= 25 and day.day == usual:
                    self._add(host, day, _amount(m * Decimal(self.rng.uniform(0.95, 1.05))), plant)
                    return True
                continue
            raise PlantingError(f"unknown family {family.name}")
        return False

    def plant(self) -> None:
        for family in sorted(self.split.families, key=lambda f: _PRIORITY.index(f.name)):
            placed = 0
            for host in self.hosts:
                if placed == family.count:
                    break
                if host.supplier in self.used:
                    continue
                if self._try(host, family):
                    self.used.add(host.supplier)
                    placed += 1
            if placed < family.count:
                raise PlantingError(
                    f"{self.split.name}: {placed} of {family.count} {family.name} hosts"
                )


def plant(
    rows: Sequence[Payment],
    split: Split,
    allocation: Mapping[str, frozenset[UUID]],
) -> tuple[list[Payment], dict[UUID, Plant]]:
    """Plant the split's declared families, in memory, on its own third's suppliers.

    Each labelled row has its own supplier, so plants never read each other's rows.

    Args:
        rows (Sequence[Payment]): One tenant's real rows.
        split (Split): The split.
        allocation (Mapping[str, frozenset[UUID]]): The thirds.

    Returns:
        tuple: The planted rows and their labels.

    Raises:
        PlantingError: Too few suppliers with the history a family needs.
    """
    tenants = {p.tenant for p in rows}
    if len(tenants) != 1:
        raise PlantingError("planting needs exactly one tenant's rows")
    planter = _Planter(rows, split, allocation[split.name], tenants.pop())
    planter.plant()
    planted = [Payment(planter.tenant, r) for r, _ in planter.made]
    return planted, {r.id: p for r, p in planter.made}
