"""The fixed-seed Isolation Forest (SPA-35)."""

from dataclasses import replace
from uuid import UUID

from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml import frozen, model, planted
from tests.unit.ml import background

LEEDS = dup.POLICIES["leeds-spending"]


def window(rows: list[Payment], record: frozen.Frozen, name: str) -> dict[UUID, feat.Features]:
    split = record.spec.split(name)
    everything = rows + record.plants[name]
    found = feat.features(LEEDS, everything, background.slots(), split.month)
    return {
        k: f
        for k in planted.targets(everything, split, record.allocation)
        if isinstance(f := found[k], feat.Features)
    }


def test_the_same_seed_reproduces_identical_scores(
    rows: list[Payment], record: frozen.Frozen
) -> None:
    train, test = window(rows, record, "development"), window(rows, record, "test")
    first = model.fit(train, seed=11, n_estimators=100, max_samples=256)
    second = model.fit(train, seed=11, n_estimators=100, max_samples=256)
    assert first.hash == second.hash
    assert first.score(test) == second.score(test)
    other = model.fit(train, seed=12, n_estimators=100, max_samples=256)
    assert other.hash != first.hash and other.score(test) != first.score(test)


def test_the_hash_moves_with_parameters_and_window(
    rows: list[Payment], record: frozen.Frozen
) -> None:
    train = window(rows, record, "development")
    params = model.Params(11, 100, 256)
    base = model.model_hash(params, train)
    assert model.model_hash(replace(params, n_estimators=300), train) != base
    key = next(iter(train))
    moved = {**train, key: replace(train[key], day_of_month=train[key].day_of_month % 28 + 1)}
    assert model.model_hash(params, moved) != base


def test_a_far_outlier_scores_above_the_window(rows: list[Payment], record: frozen.Frozen) -> None:
    train = window(rows, record, "development")
    fitted = model.fit(train, seed=11, n_estimators=100, max_samples=256)
    odd = feat.Features(12.0, 0, 9, 31, 4)
    scores = fitted.score({**train, background.TENANT: odd})
    assert scores[background.TENANT] > max(v for k, v in scores.items() if k != background.TENANT)


def test_max_samples_is_capped_at_the_window() -> None:
    tiny = {background.TENANT: feat.Features(0.0, 7, 4, 1, 4)}
    assert model.fit(tiny, seed=1, n_estimators=10, max_samples=2048).score(tiny)
