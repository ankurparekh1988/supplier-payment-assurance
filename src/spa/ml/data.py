"""The evaluation data directory and its row format: ids, dates and amounts only.

``payments.csv.gz`` holds one tenant's resolved rows (tenant, id, manifest_id, period,
record, date, amount, supplier); ``slots.csv`` holds each month's state and source rows.
No names, references or descriptions. The frozen record's planted rows use the same row
columns.
"""

from __future__ import annotations

import csv
import gzip
import io
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Final
from uuid import UUID

from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment

ROW_COLUMNS: Final = (
    "tenant",
    "id",
    "manifest_id",
    "period",
    "record",
    "date",
    "amount",
    "supplier",
)
PAYMENTS: Final = "payments.csv.gz"
SLOTS: Final = "slots.csv"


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


def month(text: str) -> date:
    """Parse ``YYYY-MM`` (or a full date) to the month's first day.

    Args:
        text (str): The month.

    Returns:
        date: Its first day.
    """
    return date.fromisoformat(f"{text[:7]}-01")


def row_fields(p: Payment) -> list[object]:
    """Encode a row in ``ROW_COLUMNS`` order.

    Args:
        p (Payment): The row.

    Returns:
        list: Its fields.
    """
    r = p.row
    return [
        p.tenant,
        r.id,
        r.manifest_id,
        r.period,
        r.record,
        r.date,
        f"{r.amount:.2f}",
        r.supplier,
    ]


def parse_row(line: Mapping[str, str]) -> Payment:
    """Decode a row read by ``csv.DictReader``.

    Args:
        line (Mapping[str, str]): The fields by column.

    Returns:
        Payment: The row.
    """
    return Payment(
        UUID(line["tenant"]),
        dup.Row(
            id=UUID(line["id"]),
            manifest_id=UUID(line["manifest_id"]),
            period=month(line["period"]),
            record=int(line["record"]),
            date=date.fromisoformat(line["date"]),
            amount=Decimal(line["amount"]),
            reference=None,
            expense=None,
            supplier=UUID(line["supplier"]),
        ),
    )


def csv_text(header: Sequence[str], lines: Iterable[Sequence[object]]) -> str:
    """Return CSV text with LF endings.

    Args:
        header (Sequence[str]): Column names.
        lines (Iterable[Sequence[object]]): Rows.

    Returns:
        str: The text.
    """
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(header)
    writer.writerows(lines)
    return out.getvalue()


def gzip_bytes(text: str) -> bytes:
    """Compress reproducibly: no file name and no time in the header.

    Args:
        text (str): The text.

    Returns:
        bytes: Gzip bytes, identical for identical text.
    """
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as gz:
        gz.write(text.encode("utf-8"))
    return buffer.getvalue()


def write_data(
    path: Path, rows: Sequence[Payment], slots: Sequence[dup.Slot], source: Mapping[date, int]
) -> None:
    """Write a data directory.

    Args:
        path (Path): The directory.
        rows (Sequence[Payment]): The resolved rows.
        slots (Sequence[dup.Slot]): Month states.
        source (Mapping[date, int]): Published rows per month.
    """
    path.mkdir(parents=True, exist_ok=True)
    ordered = sorted(rows, key=lambda p: p.row.order)
    (path / PAYMENTS).write_bytes(gzip_bytes(csv_text(ROW_COLUMNS, map(row_fields, ordered))))
    months = [(s.period.isoformat()[:7], s.state.value, source.get(s.period, 0)) for s in slots]
    (path / SLOTS).write_text(
        csv_text(("period", "state", "source_rows"), months), encoding="utf-8", newline=""
    )


def read_data(path: Path) -> Data:
    """Read a data directory.

    Args:
        path (Path): The directory.

    Returns:
        Data: Its rows and slots.
    """
    text = gzip.decompress((path / PAYMENTS).read_bytes()).decode("utf-8")
    rows = [parse_row(line) for line in csv.DictReader(io.StringIO(text))]
    slots, source = [], {}
    with (path / SLOTS).open(encoding="utf-8", newline="") as f:
        for line in csv.DictReader(f):
            first = month(line["period"])
            slots.append(dup.Slot(first, dup.SlotState(line["state"])))
            source[first] = int(line["source_rows"])
    return Data(rows, slots, source)
