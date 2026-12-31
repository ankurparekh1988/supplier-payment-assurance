"""The frozen planted set: disjoint splits, declared counts and a checked hash (SPA-35)."""

import gzip
from decimal import Decimal
from pathlib import Path
from statistics import median

import pytest

from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml import frozen, planted
from tests.unit.ml import background
from tests.unit.ml.conftest import SPEC

LEEDS = dup.POLICIES["leeds-spending"]
POSITIVE, NEGATIVE, COMPANION = planted.Label


def test_split_months_and_suppliers_are_disjoint(record: frozen.Frozen) -> None:
    spec = record.spec
    months = [s.month for s in spec.splits]
    assert len(set(months)) == 3 and not set(months) & set(spec.history)
    thirds = list(record.allocation.values())
    assert all(not (a & b) for i, a in enumerate(thirds) for b in thirds[i + 1 :])
    assert all(len(t) > 100 for t in thirds)


def test_no_pattern_family_appears_in_two_splits(record: frozen.Frozen) -> None:
    families = [{f.name for f in s.families if f.label is POSITIVE} for s in record.spec.splits]
    assert families == [{"AMOUNT_SPIKE"}, {"EARLY_REPEAT"}, {"BURST", "UNUSUAL_DAY"}]
    seen = [
        {record.labels[p.row.id].family for p in record.plants[s.name]} for s in record.spec.splits
    ]
    positives = [f & {"AMOUNT_SPIKE", "EARLY_REPEAT", "BURST", "UNUSUAL_DAY"} for f in seen]
    assert all(not (a & b) for i, a in enumerate(positives) for b in positives[i + 1 :])


def test_each_split_declares_50_positives_and_50_negatives(record: frozen.Frozen) -> None:
    for split in record.spec.splits:
        declared = {
            lab: sum(f.count for f in split.families if f.label is lab) for lab in planted.Label
        }
        assert declared[POSITIVE] == 50 and declared[NEGATIVE] == 50
        made = [record.labels[p.row.id].label for p in record.plants[split.name]]
        assert made.count(POSITIVE) == 50 and made.count(NEGATIVE) == 50
    test = [record.labels[p.row.id] for p in record.plants["test"]]
    assert sum(1 for p in test if p.label is POSITIVE and p.family == "BURST") == 25
    assert sum(1 for p in test if p.family == "UNUSUAL_DAY") == 25
    assert sum(1 for p in test if p.label is COMPANION) == 50  # two per burst


def test_fit_and_queues_use_only_their_splits_supplier_rows_including_background(
    rows: list[Payment], record: frozen.Frozen
) -> None:
    for split in record.spec.splits:
        own = record.allocation[split.name]
        everything = rows + record.plants[split.name]
        chosen = set(planted.targets(everything, split, record.allocation))
        by_id = {p.row.id: p.row for p in everything}
        assert all(by_id[i].period == split.month and by_id[i].supplier in own for i in chosen)
        unlabelled = chosen - set(record.labels)
        assert len(unlabelled) > 1000  # real background rows of the third, not only plants
        expected = {
            p.row.id
            for p in rows
            if p.row.period == split.month and p.row.supplier in own and p.row.amount > 0
        }
        assert unlabelled == expected


def test_planted_rows_never_enter_another_splits_features(
    rows: list[Payment], record: frozen.Frozen
) -> None:
    slots = background.slots()
    for split in record.spec.splits:
        own = record.allocation[split.name]
        assert all(
            p.row.period == split.month and p.row.supplier in own for p in record.plants[split.name]
        )
        alone = feat.features(LEEDS, rows + record.plants[split.name], slots, split.month)
        every = [p for s in record.spec.splits for p in record.plants[s.name]]
        together = feat.features(LEEDS, rows + every, slots, split.month)
        mine = set(planted.targets(rows + record.plants[split.name], split, record.allocation))
        assert {k: alone[k] for k in mine} == {k: together[k] for k in mine}


def test_every_labelled_plant_is_scoreable(rows: list[Payment], record: frozen.Frozen) -> None:
    slots = background.slots()
    for split in record.spec.splits:
        found = feat.features(LEEDS, rows + record.plants[split.name], slots, split.month)
        for p in record.plants[split.name]:
            if record.labels[p.row.id].label is not COMPANION:
                assert isinstance(found[p.row.id], feat.Features)


def test_amount_spikes_stay_below_the_rule_threshold(
    rows: list[Payment], record: frozen.Frozen
) -> None:
    by_supplier: dict[object, list[dup.Row]] = {}
    for p in rows:
        by_supplier.setdefault(p.row.supplier, []).append(p.row)
    for p in record.plants["development"]:
        if record.labels[p.row.id].family != "AMOUNT_SPIKE":
            continue
        r = p.row
        history = [
            h.amount
            for h in by_supplier[r.supplier]
            if h.amount > 0 and 0 < (r.date - h.date).days <= 92 and h.period <= r.period
        ]
        m = Decimal(median(history))
        assert m * Decimal("2.5") - Decimal("0.01") <= r.amount < m * 5


def test_real_rows_are_unlabelled(rows: list[Payment], record: frozen.Frozen) -> None:
    real = {p.row.id for p in rows}
    assert real.isdisjoint(record.labels)
    assert set(record.labels) == {p.row.id for ps in record.plants.values() for p in ps}


def test_the_record_is_reproducible(rows: list[Payment], frozen_dir: Path, tmp_path: Path) -> None:
    assert frozen.freeze(SPEC, rows, tmp_path) == frozen.frozen_hash(frozen_dir)


def test_a_changed_frozen_file_is_refused(frozen_dir: Path, tmp_path: Path) -> None:
    expected = frozen.frozen_hash(frozen_dir)
    for name in frozen.FILES:
        (tmp_path / name).write_bytes((frozen_dir / name).read_bytes())
    assert frozen.check_frozen(tmp_path, expected) == expected
    text = gzip.decompress((tmp_path / frozen.PLANTS).read_bytes()).decode()
    changed = text.replace("NEGATIVE", "POSITIVE", 1)
    (tmp_path / frozen.PLANTS).write_bytes(gzip.compress(changed.encode(), mtime=0))
    with pytest.raises(frozen.FrozenSetChangedError):
        frozen.read_frozen(tmp_path, expected)
    (tmp_path / frozen.PLANTS).unlink()
    with pytest.raises(frozen.FrozenSetChangedError):
        frozen.check_frozen(tmp_path, expected)


def test_too_few_suppliers_for_a_family_is_refused(rows: list[Payment]) -> None:
    spec = frozen.read_spec(SPEC)
    kept = set(sorted({p.row.supplier for p in rows}, key=str)[:30])
    few = [p for p in rows if p.row.supplier in kept]
    allocation = planted.allocate({p.row.supplier for p in few}, spec.salt)
    with pytest.raises(planted.PlantingError):
        planted.plant(few, spec.split("development"), allocation)
