"""The fixed-seed Isolation Forest (SPA-35)."""

from dataclasses import replace
from uuid import UUID

from spa.domain import anomaly_features as feat
from spa.ml import model
from tests.unit.ml import background


def test_the_same_seed_reproduces_identical_scores(
    windows: dict[str, dict[UUID, feat.Features]],
) -> None:
    train, test = windows["development"], windows["test"]
    first = model.fit(train, model.Params(11, 100, 256))
    second = model.fit(train, model.Params(11, 100, 256))
    assert first.hash == second.hash
    assert first.score(test) == second.score(test)
    other = model.fit(train, model.Params(12, 100, 256))
    assert other.hash != first.hash and other.score(test) != first.score(test)


def test_the_hash_moves_with_parameters_and_window(
    windows: dict[str, dict[UUID, feat.Features]],
) -> None:
    train = windows["development"]
    params = model.Params(11, 100, 256)
    base = model.model_hash(params, train)
    assert model.model_hash(replace(params, n_estimators=300), train) != base
    key = next(iter(train))
    moved = {**train, key: replace(train[key], day_distance=train[key].day_distance + 1)}
    assert model.model_hash(params, moved) != base


def test_a_far_outlier_scores_above_the_window(
    windows: dict[str, dict[UUID, feat.Features]],
) -> None:
    train = windows["development"]
    fitted = model.fit(train, model.Params(11, 100, 256))
    odd = feat.Features(12.0, 5.0, 15, 5.0, 8.0)  # far out on every feat/2 feature
    scores = fitted.score({**train, background.TENANT: odd})
    assert scores[background.TENANT] > max(v for k, v in scores.items() if k != background.TENANT)


def test_max_samples_is_capped_at_the_window() -> None:
    tiny = {background.TENANT: feat.Features(0.0, 7, 4, 1, 4)}
    assert model.fit(tiny, model.Params(1, 10, 2048)).score(tiny)
