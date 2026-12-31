"""A synthetic six-month background, April to September 2026, generated from a fixed seed.

No real data: suppliers are paid on fixed cycles with jittered amounts, and some are paid
monthly near month end with smaller payments between. The same seed gives the same rows.
"""

from __future__ import annotations

import random
from collections import Counter
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path
from uuid import UUID, uuid5

from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml.data import Data, write_data

TENANT = UUID("00000000-0000-0000-0000-00000000a001")
FIRST = date(2026, 4, 1)
LAST = date(2026, 9, 30)
MONTHS = [date(2026, m, 1) for m in range(4, 10)]
_NS = UUID("7d1e2c0a-3f4b-4a6e-8c2d-1b9e0f5a7c31")


def generate(suppliers: int = 1200, seed: int = 7) -> list[Payment]:
    rng = random.Random(seed)  # noqa: S311 - synthetic data, not a secret
    out: list[dup.Row] = []
    for n in range(suppliers):
        supplier = uuid5(_NS, f"supplier-{n}")
        base = Decimal(str(round(rng.lognormvariate(6.0, 1.0), 2)))
        days: list[date] = []
        if rng.random() < 0.5:
            # Paid near month end, on the usual day in two months of three.
            usual = rng.randint(25, 27)
            for m in MONTHS:
                shift = rng.choice([0, 0, rng.choice([-1, 1])])
                days.append(m.replace(day=usual + shift))
                days.extend(m.replace(day=d) for d in rng.sample(range(2, 22), 2))
        else:
            cycle = rng.choice([3, 4, 5, 7, 7, 10, 14])
            day = FIRST + timedelta(days=rng.randrange(cycle))
            while day <= LAST:
                days.append(day)
                day += timedelta(days=cycle + rng.choice([-1, 0, 0, 0, 1]))
        for k, day in enumerate(sorted(days)):
            if day > LAST:
                continue
            amount = (base * Decimal(str(round(rng.uniform(0.85, 1.15), 4)))).quantize(
                Decimal("0.01")
            )
            out.append(
                dup.Row(
                    id=uuid5(_NS, f"{n}-{k}"),
                    manifest_id=uuid5(_NS, f"manifest-{day.replace(day=1)}"),
                    period=day.replace(day=1),
                    record=n * 1000 + k,
                    date=day,
                    amount=max(amount, Decimal("1.00")),
                    reference=None,
                    expense=None,
                    supplier=supplier,
                )
            )
    return [Payment(TENANT, r) for r in out]


def slots() -> list[dup.Slot]:
    return [dup.Slot(m, dup.SlotState.CURRENT_RESOLVED) for m in MONTHS]


def data(rows: list[Payment]) -> Data:
    """The rows as a read data directory: all six months current."""
    counts = Counter(p.row.period for p in rows)
    return Data(rows, slots(), dict(counts))


def write(directory: Path, rows: list[Payment]) -> Path:
    """Write rows in the evaluation data format."""
    d = data(rows)
    write_data(directory, d.rows, d.slots, d.source_rows)
    return directory
