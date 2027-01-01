"""The planted evaluation set: supplier thirds, split months and pattern families (SPA-35).

Each split differs from the others in its month, its suppliers and its pattern families.
Planted rows exist only in memory, in their own split's month, on a supplier of that
split's third; real rows are never labelled. Everything here is a pure function of the
data and the frozen spec, so the same inputs give the same set.
"""

from __future__ import annotations

import hashlib
import random
from collections import Counter, defaultdict
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, timedelta
from decimal import ROUND_HALF_EVEN, Decimal
from enum import StrEnum
from typing import Final
from uuid import UUID, uuid5

from spa.domain import anomalies as anom
from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment

SPLITS: Final = ("development", "validation", "test")
_NS: Final = UUID("2f7a1c52-0b8e-4d0e-9a51-6c1f3e5d8b20")
_RECORD_BASE: Final = 900_000_000
_CENT: Final = Decimal("0.01")
_UNUSUAL_DAYS: Final = 4
"""An unusual day is at least this many days from every history payment's day of the month,
around the same 31-day cycle as the day-distance feature."""


class PlantingError(ValueError):
    """The data cannot hold the declared planted set; the comparison is unavailable."""


class Label(StrEnum):
    """A planted row's label. Real rows have none and are never negatives."""

    POSITIVE = "POSITIVE"
    NEGATIVE = "NEGATIVE"
    COMPANION = "COMPANION"
    """A burst's earlier planted payment: planted but unlabelled, and never eligible."""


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


def _amount(value: Decimal) -> Decimal:
    return value.quantize(_CENT, rounding=ROUND_HALF_EVEN)


def _cycle(history: list[dup.Row]) -> float:
    # The same distinct-date interval as the gap-ratio feature: a batch is one payment date.
    return feat.median_interval(history)


def _usual_day(history: list[dup.Row]) -> int:
    counts = Counter(r.date.day for r in history)
    return min(counts, key=lambda d: (-counts[d], d))


def _since(history: list[dup.Row], day: date) -> int:
    return (day - history[-1].date).days


@dataclass(frozen=True, slots=True)
class _Pattern:
    """How one family is planted.

    Attributes:
        first_day (int): The earliest day of the month it may fall on (to the 28th).
        fits (Callable): Whether a supplier's history and the day fit it.
        spread (tuple[float, float]): Its amount, as a multiple of the history's median.
    """

    first_day: int
    fits: Callable[[list[dup.Row], date], bool]
    spread: tuple[float, float]


FAMILIES: Final[dict[str, _Pattern]] = {
    # Planting order: the families fewest suppliers can hold go first.
    "MONTH_END_USUAL_DAY": _Pattern(
        2, lambda h, d: d.day >= 25 and _usual_day(h) == d.day, (0.95, 1.05)
    ),
    "EARLY_REPEAT": _Pattern(
        2, lambda h, d: _cycle(h) / 4 < _since(h, d) <= _cycle(h) / 2, (0.95, 1.05)
    ),
    "ON_CYCLE": _Pattern(
        2, lambda h, d: (g := _cycle(h)) >= 7 and round(g) == _since(h, d), (0.95, 1.05)
    ),
    "UNUSUAL_DAY": _Pattern(
        2,
        lambda h, d: min(feat.cycle_distance(d.day, r.date.day) for r in h) >= _UNUSUAL_DAYS,
        (1.0, 1.5),
    ),
    # Two companions in the six days before it make three payments in seven days.
    "BURST": _Pattern(8, lambda h, d: _since(h, d) >= 7, (0.8, 1.2)),
    # Below the rule's 5 times the median.
    "AMOUNT_SPIKE": _Pattern(2, lambda h, d: True, (2.5, 4.9)),
}
"""Every pattern family and difficult negative a spec may declare."""


class _Planter:
    def __init__(
        self,
        rows: Sequence[Payment],
        slots: Sequence[dup.Slot],
        split: Split,
        policy: dup.SourcePolicy,
        own: frozenset[UUID],
    ) -> None:
        self.split, self.policy = split, policy
        self.states = {s.period: s.state for s in slots}
        self.rng = random.Random(split.seed)  # noqa: S311 - a reproducible plant, not a secret
        grouped: dict[UUID, list[dup.Row]] = defaultdict(list)
        mine = [
            p.row
            for p in rows
            if p.row.supplier in own and p.row.amount > 0 and p.row.period <= split.month
        ]
        for r in sorted(mine, key=lambda r: r.order):
            grouped[r.supplier].append(r)
        self.hosts = [(s, anom.SupplierRows(grouped[s])) for s in sorted(grouped, key=str)]
        self.rng.shuffle(self.hosts)
        self.made: list[tuple[dup.Row, Plant]] = []

    def _row(self, supplier: UUID, day: date, amount: Decimal) -> dup.Row:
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
            supplier=supplier,
        )

    def _add(
        self, supplier: UUID, day: date, median: Decimal, spread: tuple[float, float], plant: Plant
    ) -> None:
        amount = _amount(median * Decimal(self.rng.uniform(*spread)))
        self.made.append((self._row(supplier, day, amount), plant))

    def _try(self, supplier: UUID, rows: anom.SupplierRows, family: Family) -> bool:
        """Plant one row of ``family`` on a supplier, if its history allows it.

        The plant must be scoreable and the supplier's next payment after its history, so
        nothing real sits between them and the pattern is what the features see.
        """
        pattern = FAMILIES[family.name]
        days = [self.split.month.replace(day=d) for d in range(pattern.first_day, 29)]
        self.rng.shuffle(days)
        for day in days:
            candidate = self._row(supplier, day, Decimal(1))
            history = anom.history(self.policy, self.states, rows, candidate, self.split.month)
            if isinstance(history, tuple) or history[-1].date >= day:
                continue
            if not pattern.fits(history, day):
                continue
            median = anom._median([r.amount for r in history])
            if family.name == "BURST":
                first, second = sorted(self.rng.sample(range(1, 7), 2), reverse=True)
                for back in (first, second):
                    companion = Plant(Label.COMPANION, family.name)
                    self._add(
                        supplier, day - timedelta(days=back), median, pattern.spread, companion
                    )
            self._add(supplier, day, median, pattern.spread, Plant(family.label, family.name))
            return True
        return False

    def plant(self) -> None:
        used: set[UUID] = set()
        order = list(FAMILIES)
        for family in sorted(self.split.families, key=lambda f: order.index(f.name)):
            placed = 0
            for supplier, rows in self.hosts:
                if placed == family.count:
                    break
                if supplier not in used and self._try(supplier, rows, family):
                    used.add(supplier)
                    placed += 1
            if placed < family.count:
                raise PlantingError(
                    f"{self.split.name}: {placed} of {family.count} {family.name} hosts"
                )


def plant(
    rows: Sequence[Payment],
    slots: Sequence[dup.Slot],
    split: Split,
    allocation: Mapping[str, frozenset[UUID]],
    policy: dup.SourcePolicy,
) -> tuple[list[Payment], dict[UUID, Plant]]:
    """Plant the split's declared families, in memory, on its own third's suppliers.

    Each labelled row has its own supplier, so plants never read each other's rows.

    Args:
        rows (Sequence[Payment]): One tenant's real rows.
        slots (Sequence[dup.Slot]): The data's month states.
        split (Split): The split.
        allocation (Mapping[str, frozenset[UUID]]): The thirds.
        policy (dup.SourcePolicy): The source policy.

    Returns:
        tuple: The planted rows and their labels.

    Raises:
        PlantingError: Too few suppliers with the history a family needs.
    """
    tenants = {p.tenant for p in rows}
    if len(tenants) != 1:
        raise PlantingError("planting needs exactly one tenant's rows")
    tenant = tenants.pop()
    planter = _Planter(rows, slots, split, policy, allocation[split.name])
    planter.plant()
    planted = [Payment(tenant, r) for r, _ in planter.made]
    return planted, {r.id: p for r, p in planter.made}
