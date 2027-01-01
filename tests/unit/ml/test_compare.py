"""Rules alone against rules plus model, on the same incremental capacity (SPA-35)."""

import json
from dataclasses import replace
from datetime import date
from decimal import Decimal
from fractions import Fraction
from pathlib import Path
from typing import Any
from uuid import UUID

import numpy as np
import pytest

from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from spa.ml import compare, frozen, model
from spa.ml.data import Data
from spa.ml.planted import Label, Plant
from tests.unit.ml import background
from tests.unit.ml.conftest import SPEC

LEEDS = dup.POLICIES["leeds-spending"]
POS, NEG = Plant(Label.POSITIVE, "BURST"), Plant(Label.NEGATIVE, "ON_CYCLE")
F = feat.Features(0.0, 1.0, 4, 0.5, 2.0)


def ids(n: int, start: int = 0) -> list[UUID]:
    return [UUID(int=start + i + 1) for i in range(n)]


def rows_for(keys: list[UUID], amounts: list[str] | None = None) -> dict[UUID, dup.Row]:
    out = {}
    for i, k in enumerate(keys):
        amount = Decimal(amounts[i] if amounts else f"{1000 + i}.00")
        out[k] = dup.Row(k, k, date(2026, 9, 1), i, date(2026, 9, 2), amount, None, None, k)
    return out


def comparison(
    d_recall: Fraction, low: float, model_negatives: int, rules_negatives: int = 3
) -> compare.Comparison:
    """Rules hold 10 positives; the model gains ``d_recall`` of 50 with its own negatives."""
    hits = 10 + int(d_recall * 50)
    base = compare.Measures(Fraction(10, 50), None, 0, 10, 10 + rules_negatives)
    better = compare.Measures(Fraction(hits, 50), None, 0, hits, hits + model_negatives)
    boot = compare.Bootstrap(compare.Interval(low, 0.5), None, 0)
    return compare.Comparison(base, better, d_recall, None, boot, 150, 50, 50)


# --- Eligibility and queues ------------------------------------------------------------


def test_common_rule_flags_are_outside_k_and_reported_separately() -> None:
    keys = ids(6)
    found: dict[UUID, feat.Features | feat.Unscored] = {k: F for k in keys}
    found[keys[5]] = feat.Unscored.HISTORY_GAP
    flags = {keys[0]}
    assert compare.eligible(keys, found, flags, set()) == [keys[1], keys[2], keys[3], keys[4]]
    labels = {keys[0]: POS, keys[1]: POS}
    assert compare.common_coverage(labels, flags) == Fraction(1, 2)


def test_companions_are_never_eligible(data: Data, record: frozen.Frozen) -> None:
    keys = ids(3)
    found: dict[UUID, feat.Features | feat.Unscored] = {k: F for k in keys}
    assert compare.eligible(keys, found, set(), {keys[0]}) == keys[1:]
    test = [p.row.id for p in record.plants["test"]]
    companions = {k for k in test if record.labels[k].label is Label.COMPANION}
    assert len(companions) == 50
    prepared = compare._prepare(LEEDS, data, record, record.spec.split("test"))
    assert companions.isdisjoint(prepared.pool)
    assert prepared.counts["eligible_planted_positives"] == 50


def test_both_queues_have_exactly_k_from_the_same_population() -> None:
    keys = ids(150)
    rows = rows_for(keys)
    scores = {k: float(i % 17) for i, k in enumerate(keys)}
    by_amount = compare.amount_queue(keys, rows)
    by_score = compare.score_queue(keys, scores, rows)
    for queue in (by_amount, by_score):
        assert len(queue) == len(set(queue)) == compare.K and set(queue) <= set(keys)
    assert by_amount == sorted(keys, key=lambda k: -rows[k].amount)[:100]


def test_ties_go_to_canonical_order() -> None:
    keys = ids(120)
    rows = rows_for(keys, ["500.00"] * 120)
    assert compare.amount_queue(keys[::-1], rows) == keys[:100]
    assert compare.score_queue(keys[::-1], dict.fromkeys(keys, 1.0), rows) == keys[:100]


def test_the_model_changes_the_selection_with_more_than_100_rule_flags() -> None:
    keys = ids(400)
    rows = rows_for(keys)
    flags = set(keys[:150])
    found: dict[UUID, feat.Features | feat.Unscored] = {k: F for k in keys}
    pool = compare.eligible(keys, found, flags, set())
    assert len(pool) == 250 and not flags & set(pool)
    # The model ranks the smallest amounts highest: a different hundred.
    scores = {k: -float(rows[k].amount) for k in pool}
    by_amount, by_score = compare.amount_queue(pool, rows), compare.score_queue(pool, scores, rows)
    assert not flags & (set(by_amount) | set(by_score))
    assert set(by_amount) != set(by_score)


# --- Measures --------------------------------------------------------------------------


def test_unlabelled_rows_never_count_as_negatives() -> None:
    pool = ids(150)
    labels = {pool[0]: POS, pool[120]: NEG}
    found = compare.measure(pool[:100], pool, labels)
    assert found.recall == Fraction(1, 1)
    assert found.precision == Fraction(1, 1)  # 99 unlabelled rows are not negatives
    assert found.unlabelled == 99 and found.labelled_in_k == 1


def test_no_eligible_planted_positive_makes_recall_and_the_comparison_unavailable() -> None:
    pool = ids(150)
    rows = rows_for(pool)
    labels = {pool[0]: NEG, UUID(int=999): POS}  # the positive is not eligible
    assert compare.measure(pool[:100], pool, labels).recall is None
    result = compare.compare(pool, rows, dict.fromkeys(pool, 0.0), labels)
    assert isinstance(result, compare.Unavailable)
    assert result.reason == "no eligible planted positive"


def test_undefined_precision_still_gives_an_available_comparison() -> None:
    pool = ids(150)
    rows = rows_for(pool)
    # Both labelled rows have the smallest amounts and scores: neither queue holds a label.
    labels = {pool[0]: POS, pool[1]: NEG}
    scores = {k: float(i) for i, k in enumerate(pool)}
    result = compare.compare(pool, rows, scores, labels)
    assert isinstance(result, compare.Comparison)
    assert result.rules.precision is None and result.model.precision is None
    assert result.d_precision is None
    assert result.rules.negatives_in_k == result.model.negatives_in_k == 0
    assert compare.decision(result) == "RETAIN"  # a measured result: no recall gain


def test_fewer_than_k_eligible_is_unavailable() -> None:
    pool = ids(99)
    labels = {pool[0]: POS, pool[1]: NEG}
    result = compare.compare(pool, rows_for(pool), dict.fromkeys(pool, 0.0), labels)
    assert isinstance(result, compare.Unavailable)
    assert result.reason == "fewer than K eligible payments (99 < 100)"


def test_missing_labels_are_unavailable() -> None:
    pool = ids(150)
    result = compare.compare(pool, rows_for(pool), dict.fromkeys(pool, 0.0), {pool[0]: POS})
    assert isinstance(result, compare.Unavailable) and result.reason == "missing labels"


def test_m6_recall_is_reported_for_each_of_its_two_families() -> None:
    pool = ids(150)
    labels = {
        pool[0]: Plant(Label.POSITIVE, "BURST"),
        pool[1]: Plant(Label.POSITIVE, "BURST"),
        pool[2]: Plant(Label.POSITIVE, "UNUSUAL_DAY"),
        pool[140]: Plant(Label.POSITIVE, "UNUSUAL_DAY"),
        pool[3]: NEG,
    }
    assert compare.family_recall(pool[:100], pool, labels) == {
        "BURST": Fraction(1, 1),
        "UNUSUAL_DAY": Fraction(1, 2),
    }


# --- Bootstrap -------------------------------------------------------------------------


def test_bootstrap_skips_resamples_with_no_selected_labelled_item_and_counts_them() -> None:
    pool = ids(150)
    p1, p2, n1 = pool[0], pool[1], pool[149]
    labels = {p1: POS, p2: POS, n1: NEG}
    amount = pool[:1] + pool[2:101]  # holds p1 only
    score = pool[:100]  # holds p1 and p2
    boot = compare.bootstrap(amount, score, pool, labels, resamples=400)
    # A resample drawing p2 twice leaves the amount queue with no labelled item.
    assert 0 < boot.precision_skipped < 400
    assert boot.precision is not None


def test_the_lower_bound_is_taken_on_the_recall_difference() -> None:
    pool = ids(150)
    p = pool[:4]
    labels = {**{k: POS for k in p}, pool[149]: NEG}
    amount = [p[0], *pool[10:109]]
    score = [p[0], p[1], *pool[10:108]]
    boot = compare.bootstrap(amount, score, pool, labels)
    # The score queue holds every positive the amount queue holds, so the difference is
    # never negative; separate intervals would give a negative bound.
    assert boot.recall.low >= 0.0
    assert boot.recall.high > 0.0


def test_the_bootstrap_is_reproducible() -> None:
    pool = ids(150)
    labels = {**{k: POS for k in pool[:6]}, **{k: NEG for k in pool[140:]}}
    a = compare.bootstrap(pool[3:103], pool[:100], pool, labels)
    b = compare.bootstrap(pool[3:103], pool[:100], pool, labels)
    assert a == b


def test_the_bootstrap_holds_the_label_counts() -> None:
    rng = np.random.default_rng(compare.BOOTSTRAP_SEED)
    draws = compare.stratified_draws(rng, positives=4, negatives=6, resamples=10)
    assert draws[0].shape == (10, 4) and draws[1].shape == (10, 6)


# --- Adoption --------------------------------------------------------------------------


def test_adopt_and_retain_from_fixed_inputs() -> None:
    assert compare.adopt(comparison(Fraction(1, 10), 0.01, 5))  # 5 hard negatives = 3 + 2
    assert not compare.adopt(comparison(Fraction(1, 10), 0.01, 6))  # 6 > 3 + 2
    assert not compare.adopt(comparison(Fraction(9, 100), 0.01, 0))  # gain short
    assert not compare.adopt(comparison(Fraction(1, 5), 0.0, 0))  # bound not > 0
    assert compare.decision(comparison(Fraction(1, 5), 0.0, 0)) == "RETAIN"
    assert compare.decision(comparison(Fraction(1, 5), 0.2, 0)) == "ADOPT"


def test_a_precision_drop_alone_no_longer_blocks_adoption() -> None:
    # 20 positives and 5 hard negatives against 10 and 3: within the margin of 2.
    c = replace(comparison(Fraction(1, 5), 0.2, 5), d_precision=Fraction(-1, 10))
    assert compare.adopt(c)


def test_random_recall_is_k_over_the_eligible_population() -> None:
    assert compare.random_recall(3652) == Fraction(100, 3652)
    assert compare.random_recall(100) == Fraction(1)
    assert compare.random_recall(0) is None


# --- The command -----------------------------------------------------------------------


def run(command: str, data_dir: Path, record: Path, expected: str, out: Path) -> None:
    compare.main(
        [
            *(command, "--data", str(data_dir), "--frozen", str(record)),
            *("--expect", expected, "--report", str(out)),
            *(("--tracking", str(out.parent / "mlruns")) if command == "evaluate" else ()),
        ]
    )


def read(path: Path) -> dict[str, Any]:
    written: dict[str, Any] = json.loads(path.read_text(encoding="utf-8"))
    return written


@pytest.fixture(scope="module")
def data_dir(rows: list[feat.Payment], tmp_path_factory: pytest.TempPathFactory) -> Path:
    return background.write(tmp_path_factory.mktemp("data"), rows)


@pytest.fixture(scope="module")
def frozen_out(frozen_dir: Path) -> tuple[Path, str]:
    return frozen_dir, frozen.frozen_hash(frozen_dir)


@pytest.fixture(scope="module")
def report(
    data_dir: Path, frozen_out: tuple[Path, str], tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Any]:
    out = tmp_path_factory.mktemp("report") / "report.json"
    run("evaluate", data_dir, *frozen_out, out)
    return read(out)


def test_the_report_records_eligibility_versions_and_the_decision(report: dict[str, Any]) -> None:
    assert report["decision"] in {"ADOPT", "RETAIN", "UNAVAILABLE"}
    assert report["eligible"] is True
    for name in ("development", "validation", "test"):
        counts = report["splits"][name]["counts"]
        assert counts["source_rows"] >= counts["resolved_rows"] >= counts["date_covered_rows"]
        assert counts["date_covered_rows"] >= counts["scoreable_rows"] >= counts["eligible_rows"]
        assert counts["eligible_population"] == (
            counts["eligible_rows"]
            + counts["eligible_planted_positives"]
            + counts["eligible_planted_negatives"]
        )
    assert report["splits"]["development"]["counts"]["eligible_rows"] >= 1000
    versions = report["versions"]
    assert versions["features"] == "feat/2" and versions["rules"].startswith("3afe4828")
    assert len(versions["frozen"]) == 64 and len(versions["model"]) == 64
    assert report["repeat_run_match"] is True
    assert report["tracking"] == "written"
    assert set(report["test"]["family_recall"]["rules_plus_model"]) == {"BURST", "UNUSUAL_DAY"}
    assert "common_rule_coverage" in report["splits"]["test"]


def test_the_report_uses_the_specified_model_without_a_grid(report: dict[str, Any]) -> None:
    assert report["model"] == {"seed": 20260701, "n_estimators": 100, "max_samples": 256}
    assert set(report["validation"]) == {"recall", "random_recall"}  # a sanity check only
    assert report["criteria"]["hard_negative_margin"] == 2
    assert "precision_drop" not in report["criteria"]


def test_supplier_relative_features_let_the_model_see_timing_patterns(
    report: dict[str, Any],
) -> None:
    # Synthetic regression evidence only: with feat/1 the model found no planted burst here.
    families = report["test"]["family_recall"]
    for name in ("BURST", "UNUSUAL_DAY"):
        assert families["rules_plus_model"][name] > families["rules"][name]


def test_each_reported_comparison_carries_its_random_baseline(report: dict[str, Any]) -> None:
    for name, section in (("validation", "validation"), ("development", "development")):
        population = report["splits"][name]["counts"]["eligible_population"]
        assert report[section]["random_recall"] == pytest.approx(100 / population)
    population = report["splits"]["test"]["counts"]["eligible_population"]
    assert report["test"]["random_recall"] == pytest.approx(100 / population)
    for side in ("rules", "rules_plus_model"):
        assert {"negatives_in_k", "positives_in_k", "labelled_in_k"} <= set(report["test"][side])


def test_the_frozen_hash_is_checked_before_scoring(
    data_dir: Path, frozen_out: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_: object, **__: object) -> None:
        raise AssertionError("fitted before the frozen check")

    monkeypatch.setattr(model, "fit", never)
    out = tmp_path / "report.json"
    with pytest.raises(frozen.FrozenSetChangedError):
        run("evaluate", data_dir, frozen_out[0], "0" * 64, out)
    assert not out.exists()


def test_a_tracking_failure_leaves_the_report_complete(
    data_dir: Path, frozen_out: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*_: object, **__: object) -> None:
        raise OSError("store unavailable")

    canned = {"versions": {}, "decision": "RETAIN"}
    monkeypatch.setattr(compare, "evaluate", lambda *_: dict(canned))
    monkeypatch.setattr(compare, "_track", broken)
    out = tmp_path / "report.json"
    run("evaluate", data_dir, *frozen_out, out)
    assert read(out) == canned | {"tracking": "not written: OSError"}


def test_changed_data_is_refused_before_any_fit(
    rows: list[feat.Payment],
    frozen_out: tuple[Path, str],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def never(*_: object, **__: object) -> None:
        raise AssertionError("fitted on other data")

    monkeypatch.setattr(model, "fit", never)
    changed = background.write(tmp_path / "data", rows[:-1])
    out = tmp_path / "report.json"
    with pytest.raises(frozen.FrozenSetChangedError, match="data differs"):
        run("evaluate", changed, *frozen_out, out)
    assert not out.exists()


def test_eligibility_records_the_counts_and_fits_nothing(
    data_dir: Path, frozen_out: tuple[Path, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def never(*_: object, **__: object) -> None:
        raise AssertionError("fitted in an eligibility run")

    monkeypatch.setattr(model, "fit", never)
    monkeypatch.setattr(compare, "_track", never)
    out = tmp_path / "eligibility.json"
    run("eligibility", data_dir, *frozen_out, out)
    written = read(out)
    assert written["eligible"] is True and "decision" not in written
    assert written["splits"]["development"]["counts"]["eligible_population"] >= 1000


def test_planted_rows_never_lift_a_split_over_its_floor(
    data: Data, record: frozen.Frozen, monkeypatch: pytest.MonkeyPatch
) -> None:
    sha = "0" * 64
    counted, _ = compare.eligibility(data, record, sha)
    real = counted["splits"]["development"]["counts"]
    assert real["eligible_population"] > real["eligible_rows"]
    # A floor the real rows miss but the pool with its plants would meet.
    monkeypatch.setattr(compare, "MIN_DEVELOPMENT", real["eligible_rows"] + 1)
    report, _ = compare.eligibility(data, record, sha)
    assert report["eligible"] is False
    assert report["reason"].startswith("development has ")


# --- Background before plants ------------------------------------------------------------


def _payment(supplier: UUID, n: int, day: date, amount: str) -> feat.Payment:
    period = day.replace(day=1)
    row = dup.Row(
        UUID(int=n), UUID(int=period.month), period, n, day, Decimal(amount), None, None, supplier
    )
    return feat.Payment(background.TENANT, row)


def _record_with_one_borrowed_history() -> tuple[Data, frozen.Frozen]:
    """999 eligible July payments, and one whose fourth history payment is a plant."""
    rows, n = [], 0
    dates = [date(2026, 4, 20), date(2026, 5, 10), date(2026, 6, 1), date(2026, 6, 20)]
    for s in range(999):
        supplier = UUID(int=10**6 + s)
        for day in [*dates, date(2026, 7, 15)]:
            n += 1
            rows.append(_payment(supplier, n, day, "100.00"))
    host = UUID(int=2 * 10**6)
    borrowed = [date(2026, 4, 2), date(2026, 5, 15), date(2026, 6, 1), date(2026, 6, 25)]
    for day in [*borrowed, date(2026, 7, 31)]:
        n += 1
        rows.append(_payment(host, n, day, "100.00"))
    spike = _payment(host, 10**7, date(2026, 7, 2), "300.00")
    spec = frozen.read_spec(SPEC)
    own = frozenset({p.row.supplier for p in rows})
    allocation = {"development": own, "validation": frozenset(), "test": frozenset()}
    plants = {"development": [spike], "validation": [], "test": []}
    labels = {spike.row.id: Plant(Label.POSITIVE, "AMOUNT_SPIKE")}
    return background.data(rows), frozen.Frozen(spec, allocation, plants, labels, "")


def test_a_plant_never_makes_a_background_payment_eligible() -> None:
    data, record = _record_with_one_borrowed_history()
    report, runs = compare.eligibility(data, record, "0" * 64)
    counts = report["splits"]["development"]["counts"]
    assert counts["eligible_rows"] == 999
    assert counts["eligible_planted_positives"] == 1
    assert report["eligible"] is False
    assert report["reason"] == "development has 999 eligible rows (< 1000)"
    assert UUID(int=10**7) in runs["development"].pool  # the plant itself is still measured


def test_the_training_window_does_not_depend_on_the_development_plants(
    data: Data, record: frozen.Frozen, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[dict[UUID, feat.Features]] = []

    class StopFitError(Exception):
        pass

    def capture(features: dict[UUID, feat.Features], params: model.Params) -> model.Model:
        seen.append(dict(features))
        raise StopFitError

    monkeypatch.setattr(model, "fit", capture)
    without = replace(record, plants={**record.plants, "development": []})
    for r in (record, without):
        with pytest.raises(StopFitError):
            compare.evaluate(data, r, "0" * 64)
    planted_ids = {p.row.id for p in record.plants["development"]}
    assert seen[0] == seen[1]
    assert planted_ids.isdisjoint(seen[0])
    alone = feat.features(LEEDS, data.rows, data.slots, date(2026, 7, 1))
    assert all(alone[k] == f for k, f in seen[0].items())


def test_an_undefined_precision_no_longer_stops_the_comparison(
    data: Data, record: frozen.Frozen, monkeypatch: pytest.MonkeyPatch
) -> None:
    planted_ids = set(record.labels)

    class Fixed:
        params = model.Params(1, 1, 1)
        hash = "f" * 64

        def score(self, features: dict[UUID, feat.Features]) -> dict[UUID, float]:
            # Every planted row ranks below every real one: no labelled row in the 100.
            return {
                k: (0.0 if k in planted_ids else 1.0 + f.log_amount_z) for k, f in features.items()
            }

    monkeypatch.setattr(model, "fit", lambda *_: Fixed())
    report = compare.evaluate(data, record, "0" * 64)
    assert report["decision"] == "RETAIN" and "reason" not in report
    test = report["test"]
    rules, scored = test["rules"], test["rules_plus_model"]
    assert rules["precision"] is not None and rules["labelled_in_k"] > 0
    assert scored["precision"] is None and scored["labelled_in_k"] == 0
    assert scored["recall"] == 0.0 and scored["unlabelled_in_k"] == compare.K
    assert scored["negatives_in_k"] == 0
    assert test["difference"] == {"recall": -rules["recall"], "precision": None}
    assert test["bootstrap"]["recall"]["low"] <= 0
