"""The frozen planted set: disjoint splits, declared counts and a checked hash (SPA-35)."""

import gzip
import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from statistics import median
from uuid import UUID

import pytest

from spa.domain import anomalies as anom
from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml import frozen, model, planted
from spa.ml.data import Data
from tests.unit.domain.anomaly_builders import history
from tests.unit.ml import background
from tests.unit.ml.conftest import SPEC

LEEDS = dup.POLICIES["leeds-spending"]
POSITIVE, NEGATIVE, COMPANION = planted.Label


def test_split_months_and_suppliers_are_disjoint(record: frozen.Frozen) -> None:
    spec = record.spec
    months = [s.month for s in spec.splits]
    history = json.loads(SPEC.read_text(encoding="utf-8"))["history"]
    assert len(set(months)) == 3 and not {m.isoformat()[:7] for m in months} & set(history)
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
    rows: list[Payment],
    record: frozen.Frozen,
    split_features: dict[str, dict[UUID, feat.Features | feat.Unscored]],
) -> None:
    slots = background.slots()
    for split in record.spec.splits:
        own = record.allocation[split.name]
        assert all(
            p.row.period == split.month and p.row.supplier in own for p in record.plants[split.name]
        )
        alone = split_features[split.name]
        every = [p for s in record.spec.splits for p in record.plants[s.name]]
        together = feat.features(LEEDS, rows + every, slots, split.month)
        mine = set(planted.targets(rows + record.plants[split.name], split, record.allocation))
        assert {k: alone[k] for k in mine} == {k: together[k] for k in mine}


def test_every_labelled_plant_is_scoreable(
    record: frozen.Frozen, split_features: dict[str, dict[UUID, feat.Features | feat.Unscored]]
) -> None:
    for split in record.spec.splits:
        found = split_features[split.name]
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
            if h.amount > 0
            and 0 < (r.date - h.date).days <= anom.HISTORY_DAYS
            and h.period <= r.period
        ]
        m = Decimal(median(history))
        assert m * Decimal("2.5") - Decimal("0.01") <= r.amount < m * 5


def test_real_rows_are_unlabelled(rows: list[Payment], record: frozen.Frozen) -> None:
    real = {p.row.id for p in rows}
    assert real.isdisjoint(record.labels)
    assert set(record.labels) == {p.row.id for ps in record.plants.values() for p in ps}


def test_the_record_is_reproducible(data: Data, frozen_dir: Path, tmp_path: Path) -> None:
    assert frozen.freeze(SPEC, data, tmp_path) == frozen.frozen_hash(frozen_dir)


def test_other_data_than_the_frozen_data_is_refused(data: Data, frozen_dir: Path) -> None:
    expected = frozen.frozen_hash(frozen_dir)
    other = replace(data, rows=data.rows[1:])
    with pytest.raises(frozen.FrozenSetChangedError, match="data differs"):
        frozen.read_frozen(frozen_dir, expected, other)


def test_an_unknown_family_is_refused_when_the_spec_is_read(tmp_path: Path) -> None:
    raw = json.loads(SPEC.read_text(encoding="utf-8"))
    raw["splits"]["test"]["families"][0]["family"] = "NEW_PATTERN"
    (tmp_path / "spec.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(planted.PlantingError, match="unknown family NEW_PATTERN"):
        frozen.read_spec(tmp_path / "spec.json")


@pytest.mark.parametrize(("day", "unusual"), [(2, False), (3, False), (4, True)])
def test_unusual_day_planting_measures_days_around_the_month_end(day: int, unusual: bool) -> None:
    # Every history payment is on the 31st: day 2 is 2 days on, around the month end.
    found = history("100.00", date(2026, 5, 31), date(2026, 7, 31), date(2026, 8, 31))
    fits = planted.FAMILIES["UNUSUAL_DAY"].fits
    assert fits(found, date(2026, 9, day)) is unusual


def test_one_near_history_day_keeps_a_day_from_being_unusual() -> None:
    found = history("100.00", date(2026, 7, 31), date(2026, 8, 12), date(2026, 8, 31))
    fits = planted.FAMILIES["UNUSUAL_DAY"].fits
    assert fits(found, date(2026, 9, 4)) is True  # 4 from the 31st, 8 from the 12th
    assert fits(found, date(2026, 9, 10)) is False  # 2 from the 12th


def test_a_batch_supplier_plants_on_its_cycle_of_distinct_dates() -> None:
    # Two payments on each of 1, 8 and 15 September: a 7-day cycle, not a 0-day median.
    days = [date(2026, 9, d) for d in (1, 1, 8, 8, 15, 15)]
    found = history("100.00", *days)
    assert planted.FAMILIES["ON_CYCLE"].fits(found, date(2026, 9, 22)) is True
    assert planted.FAMILIES["EARLY_REPEAT"].fits(found, date(2026, 9, 18)) is True


def test_the_spec_fixes_one_model_and_no_grid() -> None:
    spec = frozen.read_spec(SPEC)
    assert spec.version == "frozen/2"
    assert spec.params == model.Params(seed=20260701, n_estimators=100, max_samples=256)


def test_an_earlier_spec_version_is_refused(tmp_path: Path) -> None:
    raw = json.loads(SPEC.read_text(encoding="utf-8"))
    raw["version"] = "frozen/1"
    (tmp_path / "spec.json").write_text(json.dumps(raw), encoding="utf-8")
    with pytest.raises(frozen.SpecVersionError, match="frozen/1"):
        frozen.read_spec(tmp_path / "spec.json")


def test_no_plant_is_placed_on_a_history_with_a_missing_month(data: Data) -> None:
    spec = frozen.read_spec(SPEC)
    allocation = planted.allocate({p.row.supplier for p in data.rows}, spec.salt)
    # Every July history window reaches into May, so no host is scoreable.
    slots = [
        dup.Slot(s.period, dup.SlotState.PENDING) if s.period.month == 5 else s for s in data.slots
    ]
    with pytest.raises(planted.PlantingError, match="development: 0 of"):
        planted.plant(data.rows, slots, spec.split("development"), allocation, LEEDS)


def test_a_changed_frozen_file_is_refused(data: Data, frozen_dir: Path, tmp_path: Path) -> None:
    expected = frozen.frozen_hash(frozen_dir)
    for name in frozen.FILES:
        (tmp_path / name).write_bytes((frozen_dir / name).read_bytes())
    assert frozen.check_frozen(tmp_path, expected) == expected
    text = gzip.decompress((tmp_path / frozen.PLANTS).read_bytes()).decode()
    changed = text.replace("NEGATIVE", "POSITIVE", 1)
    (tmp_path / frozen.PLANTS).write_bytes(gzip.compress(changed.encode(), mtime=0))
    with pytest.raises(frozen.FrozenSetChangedError):
        frozen.read_frozen(tmp_path, expected, data)
    (tmp_path / frozen.PLANTS).unlink()
    with pytest.raises(frozen.FrozenSetChangedError):
        frozen.check_frozen(tmp_path, expected)


def test_too_few_suppliers_for_a_family_is_refused(rows: list[Payment]) -> None:
    spec = frozen.read_spec(SPEC)
    kept = set(sorted({p.row.supplier for p in rows}, key=str)[:30])
    few = [p for p in rows if p.row.supplier in kept]
    allocation = planted.allocate({p.row.supplier for p in few}, spec.salt)
    with pytest.raises(planted.PlantingError):
        planted.plant(few, background.slots(), spec.split("development"), allocation, LEEDS)


def test_changed_month_states_or_source_counts_are_refused(data: Data, frozen_dir: Path) -> None:
    expected = frozen.frozen_hash(frozen_dir)
    july = dup.Slot(data.slots[3].period, dup.SlotState.CURRENT_UNRESOLVED)
    states = replace(data, slots=[*data.slots[:3], july, *data.slots[4:]])
    counts = replace(data, source_rows={**data.source_rows, july.period: 1})
    for other in (states, counts):
        with pytest.raises(frozen.FrozenSetChangedError, match="data differs"):
            frozen.read_frozen(frozen_dir, expected, other)
