"""The evaluation data directory: one tenant's resolved rows and its month slots.

``payments.csv.gz`` (or ``payments.csv``) holds tenant, id, manifest_id, period, record,
date, amount and supplier per resolved row; ``slots.csv`` holds period, state and the
month's source rows. Ids only: no names, references or descriptions.
"""

from __future__ import annotations

import csv
import gzip
import io
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from uuid import UUID

from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment


@dataclass(frozen=True, slots=True)
class Data:
    """A read data directory.

    Attributes:
        rows (list[Payment]): The resolved rows.
        slots (list[dup.Slot]): Month states.
        source_rows (dict[date, int]): Published rows per month, resolved or not.
    """

    rows: list[Payment]
    slots: list[dup.Slot]
    source_rows: dict[date, int]


def _month(text: str) -> date:
    return date.fromisoformat(f"{text[:7]}-01")


def read_data(path: Path) -> Data:
    """Read a data directory.

    Args:
        path (Path): The directory.

    Returns:
        Data: Its rows and slots.
    """
    packed = path / "payments.csv.gz"
    if packed.exists():
        text = gzip.decompress(packed.read_bytes()).decode("utf-8")
    else:
        text = (path / "payments.csv").read_text(encoding="utf-8")
    rows = [
        Payment(
            UUID(line["tenant"]),
            dup.Row(
                id=UUID(line["id"]),
                manifest_id=UUID(line["manifest_id"]),
                period=_month(line["period"]),
                record=int(line["record"]),
                date=date.fromisoformat(line["date"]),
                amount=Decimal(line["amount"]),
                reference=None,
                expense=None,
                supplier=UUID(line["supplier"]),
            ),
        )
        for line in csv.DictReader(io.StringIO(text))
    ]
    slots, source = [], {}
    with (path / "slots.csv").open(encoding="utf-8", newline="") as f:
        for line in csv.DictReader(f):
            month = _month(line["period"])
            slots.append(dup.Slot(month, dup.SlotState(line["state"])))
            source[month] = int(line["source_rows"])
    return Data(rows, slots, source)
