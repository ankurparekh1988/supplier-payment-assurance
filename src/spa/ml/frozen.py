"""The frozen evaluation record: spec, allocation, plants and labels, hashed (SPA-35).

``freeze`` writes the record from the data and the spec before any fit; its SHA-256 goes
into the evidence. ``check_frozen`` refuses a record whose hash differs, so the labels a
model is measured against are the ones declared before tuning.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any, Final
from uuid import UUID

from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml.planted import SPLITS, Family, Label, Plant, Split, allocate, plant

SPEC: Final = "spec.json"
ALLOCATION: Final = "allocation.json"
PLANTS: Final = "plants.csv.gz"
FILES: Final = (SPEC, ALLOCATION, PLANTS)
PLANT_COLUMNS: Final = (
    "split",
    "label",
    "family",
    "tenant",
    "id",
    "manifest_id",
    "period",
    "record",
    "date",
    "amount",
    "supplier",
)


def data_hash(rows: Sequence[Payment]) -> str:
    """Return the SHA-256 of the data a record was frozen from.

    Args:
        rows (Sequence[Payment]): The real rows.

    Returns:
        str: Hex digest over every row's tenant, id, month, record, date, amount and supplier.
    """
    lines = sorted(
        f"{p.tenant},{r.id},{r.period},{r.record},{r.date},{r.amount:.2f},{r.supplier}\n"
        for p in rows
        for r in (p.row,)
    )
    return hashlib.sha256("".join(lines).encode("ascii")).hexdigest()


class FrozenSetChangedError(ValueError):
    """The frozen record differs from the one recorded before the fit."""


@dataclass(frozen=True, slots=True)
class Spec:
    """The frozen spec.

    Attributes:
        source (str): The source policy key.
        history (tuple[date, ...]): History-only months.
        splits (tuple[Split, ...]): Development, validation and test, in order.
        salt (str): The supplier-allocation salt.
        model_seed (int): The model's ``random_state``.
        grid (tuple[tuple[int, int], ...]): (n_estimators, max_samples) choices.
        raw (dict): The file as read, recorded in the report.
    """

    source: str
    history: tuple[date, ...]
    splits: tuple[Split, ...]
    salt: str
    model_seed: int
    grid: tuple[tuple[int, int], ...]
    raw: dict[str, Any]

    def split(self, name: str) -> Split:
        """Return a split by name.

        Args:
            name (str): The split.

        Returns:
            Split: It.
        """
        [found] = [s for s in self.splits if s.name == name]
        return found


def _month(text: str) -> date:
    return date.fromisoformat(f"{text}-01")


def read_spec(path: Path) -> Spec:
    """Read a spec file.

    Args:
        path (Path): ``spec.json``.

    Returns:
        Spec: The parsed spec.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    splits = tuple(
        Split(
            name=name,
            month=_month(raw["splits"][name]["month"]),
            seed=int(raw["splits"][name]["seed"]),
            families=tuple(
                Family(f["family"], Label(f["label"]), int(f["count"]))
                for f in raw["splits"][name]["families"]
            ),
        )
        for name in SPLITS
    )
    return Spec(
        source=raw["source"],
        history=tuple(_month(m) for m in raw["history"]),
        splits=splits,
        salt=raw["allocation_salt"],
        model_seed=int(raw["model_seed"]),
        grid=tuple(
            (int(n), int(s))
            for n in raw["grid"]["n_estimators"]
            for s in raw["grid"]["max_samples"]
        ),
        raw=raw,
    )


def frozen_hash(path: Path) -> str:
    """Return the SHA-256 over the record's files, by name.

    Args:
        path (Path): The frozen directory.

    Returns:
        str: Hex digest.
    """
    digest = hashlib.sha256()
    for name in FILES:
        data = (path / name).read_bytes()
        digest.update(f"{name}\0{len(data)}\0".encode("ascii"))
        digest.update(data)
    return digest.hexdigest()


def check_frozen(path: Path, expected: str) -> str:
    """Refuse a record that is not the one recorded before the fit.

    Args:
        path (Path): The frozen directory.
        expected (str): The recorded SHA-256.

    Returns:
        str: The hash, when it matches.

    Raises:
        FrozenSetChangedError: A file is missing or the hash differs.
    """
    try:
        actual = frozen_hash(path)
    except FileNotFoundError as exc:
        raise FrozenSetChangedError(str(exc.filename)) from exc
    if actual != expected:
        raise FrozenSetChangedError(actual)
    return actual


@dataclass(frozen=True, slots=True)
class Frozen:
    """A read frozen record.

    Attributes:
        spec (Spec): The spec.
        allocation (dict[str, frozenset[UUID]]): The supplier thirds.
        plants (dict[str, list[Payment]]): Planted rows, by split.
        labels (dict[UUID, Plant]): Every planted row's label.
        data (str): The hash of the data it was frozen from.
    """

    spec: Spec
    allocation: dict[str, frozenset[UUID]]
    plants: dict[str, list[Payment]]
    labels: dict[UUID, Plant]
    data: str


def _plant_lines(spec: Spec, rows: Sequence[Payment]) -> tuple[dict[str, frozenset[UUID]], str]:
    allocation = allocate({p.row.supplier for p in rows}, spec.salt)
    out = io.StringIO()
    writer = csv.writer(out, lineterminator="\n")
    writer.writerow(PLANT_COLUMNS)
    for split in spec.splits:
        planted, labels = plant(rows, split, allocation)
        for p in planted:
            r, lab = p.row, labels[p.row.id]
            writer.writerow(
                [
                    split.name,
                    lab.label.value,
                    lab.family,
                    p.tenant,
                    r.id,
                    r.manifest_id,
                    r.period.isoformat(),
                    r.record,
                    r.date.isoformat(),
                    f"{r.amount:.2f}",
                    r.supplier,
                ]
            )
    return allocation, out.getvalue()


def freeze(spec_path: Path, rows: Sequence[Payment], out: Path) -> str:
    """Write the frozen record for the data, before any fit.

    Args:
        spec_path (Path): The spec file.
        rows (Sequence[Payment]): One tenant's real rows.
        out (Path): The frozen directory to write.

    Returns:
        str: The record's SHA-256.
    """
    spec = read_spec(spec_path)
    allocation, lines = _plant_lines(spec, rows)
    out.mkdir(parents=True, exist_ok=True)
    (out / SPEC).write_bytes(spec_path.read_bytes())
    thirds: dict[str, object] = {"data": data_hash(rows)}
    thirds |= {name: sorted(str(s) for s in allocation[name]) for name in SPLITS}
    (out / ALLOCATION).write_text(json.dumps(thirds, indent=1) + "\n", encoding="utf-8")
    buffer = io.BytesIO()
    with gzip.GzipFile(filename="", mode="wb", fileobj=buffer, mtime=0) as gz:
        gz.write(lines.encode("utf-8"))
    (out / PLANTS).write_bytes(buffer.getvalue())
    return frozen_hash(out)


def read_frozen(path: Path, expected: str) -> Frozen:
    """Check the record's hash, then read it.

    Args:
        path (Path): The frozen directory.
        expected (str): The recorded SHA-256.

    Returns:
        Frozen: The record.
    """
    check_frozen(path, expected)
    spec = read_spec(path / SPEC)
    thirds = json.loads((path / ALLOCATION).read_text(encoding="utf-8"))
    allocation = {name: frozenset(UUID(s) for s in thirds[name]) for name in SPLITS}
    plants: dict[str, list[Payment]] = {name: [] for name in SPLITS}
    labels: dict[UUID, Plant] = {}
    text = gzip.decompress((path / PLANTS).read_bytes()).decode("utf-8")
    for line in csv.DictReader(io.StringIO(text)):
        r = dup.Row(
            id=UUID(line["id"]),
            manifest_id=UUID(line["manifest_id"]),
            period=date.fromisoformat(line["period"]),
            record=int(line["record"]),
            date=date.fromisoformat(line["date"]),
            amount=Decimal(line["amount"]),
            reference=None,
            expense=None,
            supplier=UUID(line["supplier"]),
        )
        plants[line["split"]].append(Payment(UUID(line["tenant"]), r))
        labels[r.id] = Plant(Label(line["label"]), line["family"])
    return Frozen(spec, allocation, plants, labels, thirds["data"])
