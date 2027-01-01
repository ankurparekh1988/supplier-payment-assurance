"""The frozen evaluation record: spec, allocation, plants and labels, hashed (SPA-35).

``freeze`` writes the record from the data and the spec before any fit; its SHA-256 goes
into the evidence. ``read_frozen`` refuses a record whose hash differs, and data other than
the data it was frozen from, so the labels a model is measured against are the ones
declared before tuning.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from dataclasses import dataclass
from pathlib import Path
from typing import Final
from uuid import UUID

from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml.data import (
    ROW_COLUMNS,
    Data,
    csv_text,
    gzip_bytes,
    month,
    parse_row,
    row_fields,
)
from spa.ml.model import Params
from spa.ml.planted import (
    FAMILIES,
    SPLITS,
    Family,
    Label,
    Plant,
    PlantingError,
    Split,
    allocate,
    plant,
)

SPEC_VERSION: Final = "frozen/2"
"""One fixed model and no grid; ``frozen/1`` was run by the earlier method."""
SPEC: Final = "spec.json"
ALLOCATION: Final = "allocation.json"
PLANTS: Final = "plants.csv.gz"
FILES: Final = (SPEC, ALLOCATION, PLANTS)
PLANT_COLUMNS: Final = ("split", "label", "family", *ROW_COLUMNS)


def data_hash(data: Data) -> str:
    """Return the SHA-256 of the data a record is frozen from.

    Args:
        data (Data): The real rows, month states and source counts.

    Returns:
        str: Hex digest over every row's encoded fields, in sorted order, then every month.
    """
    lines = sorted(",".join(map(str, row_fields(p))) + "\n" for p in data.rows)
    months = sorted(
        f"{s.period},{s.state.value},{data.source_rows.get(s.period, 0)}\n" for s in data.slots
    )
    return hashlib.sha256("".join(lines + months).encode("ascii")).hexdigest()


class FrozenSetChangedError(ValueError):
    """The frozen record, or the data it was frozen from, differs from the one recorded."""


class SpecVersionError(ValueError):
    """A spec this code does not run: an earlier experiment keeps its own method."""


@dataclass(frozen=True, slots=True)
class Spec:
    """The frozen spec.

    Attributes:
        version (str): The spec's version.
        source (str): The source policy key.
        splits (tuple[Split, ...]): Development, validation and test, in order.
        salt (str): The supplier-allocation salt.
        params (Params): The one model: seed, trees and rows per tree.
    """

    version: str
    source: str
    splits: tuple[Split, ...]
    salt: str
    params: Params

    def split(self, name: str) -> Split:
        """Return a split by name.

        Args:
            name (str): The split.

        Returns:
            Split: It.
        """
        [found] = [s for s in self.splits if s.name == name]
        return found


def _family(f: dict[str, object]) -> Family:
    name = str(f["family"])
    if name not in FAMILIES:
        raise PlantingError(f"unknown family {name}")
    return Family(name, Label(str(f["label"])), int(str(f["count"])))


def read_spec(path: Path) -> Spec:
    """Read a spec file.

    Args:
        path (Path): ``spec.json``.

    Returns:
        Spec: The parsed spec.

    Raises:
        PlantingError: A family this code cannot plant.
        SpecVersionError: Not a ``frozen/2`` spec.
    """
    raw = json.loads(path.read_text(encoding="utf-8"))
    if raw.get("version") != SPEC_VERSION:
        raise SpecVersionError(f"spec {raw.get('version')} is not {SPEC_VERSION}")
    splits = tuple(
        Split(
            name=name,
            month=month(raw["splits"][name]["month"]),
            seed=int(raw["splits"][name]["seed"]),
            families=tuple(_family(f) for f in raw["splits"][name]["families"]),
        )
        for name in SPLITS
    )
    fixed = raw["model"]
    return Spec(
        version=raw["version"],
        source=raw["source"],
        splits=splits,
        salt=raw["allocation_salt"],
        params=Params(int(fixed["seed"]), int(fixed["n_estimators"]), int(fixed["max_samples"])),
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
    """A checked frozen record.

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


def freeze(spec_path: Path, data: Data, out: Path) -> str:
    """Write the frozen record for the data, before any fit.

    Args:
        spec_path (Path): The spec file.
        data (Data): One tenant's real rows and month states.
        out (Path): The frozen directory to write.

    Returns:
        str: The record's SHA-256.
    """
    spec = read_spec(spec_path)
    policy = dup.POLICIES[spec.source]
    allocation = allocate({p.row.supplier for p in data.rows}, spec.salt)
    lines: list[list[object]] = []
    for split in spec.splits:
        planted, labels = plant(data.rows, data.slots, split, allocation, policy)
        for p in planted:
            lab = labels[p.row.id]
            lines.append([split.name, lab.label.value, lab.family, *row_fields(p)])
    out.mkdir(parents=True, exist_ok=True)
    (out / SPEC).write_bytes(spec_path.read_bytes())
    thirds: dict[str, object] = {"data": data_hash(data)}
    thirds |= {name: sorted(str(s) for s in allocation[name]) for name in SPLITS}
    (out / ALLOCATION).write_text(json.dumps(thirds, indent=1) + "\n", encoding="utf-8")
    (out / PLANTS).write_bytes(gzip_bytes(csv_text(PLANT_COLUMNS, lines)))
    return frozen_hash(out)


def read_frozen(path: Path, expected: str, data: Data) -> Frozen:
    """Check the record's hash and that ``data`` is what it was frozen from, then read it.

    Args:
        path (Path): The frozen directory.
        expected (str): The recorded SHA-256.
        data (Data): The data to evaluate.

    Returns:
        Frozen: The record.

    Raises:
        FrozenSetChangedError: The record or the data differs.
    """
    check_frozen(path, expected)
    thirds = json.loads((path / ALLOCATION).read_text(encoding="utf-8"))
    if data_hash(data) != thirds["data"]:
        raise FrozenSetChangedError("the data differs from the frozen record")
    allocation = {name: frozenset(UUID(s) for s in thirds[name]) for name in SPLITS}
    plants: dict[str, list[Payment]] = {name: [] for name in SPLITS}
    labels: dict[UUID, Plant] = {}
    text = gzip.decompress((path / PLANTS).read_bytes()).decode("utf-8")
    for line in csv.DictReader(io.StringIO(text)):
        p = parse_row(line)
        plants[line["split"]].append(p)
        labels[p.row.id] = Plant(Label(line["label"]), line["family"])
    return Frozen(read_spec(path / SPEC), allocation, plants, labels, thirds["data"])
