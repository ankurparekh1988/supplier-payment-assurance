"""A fixed-seed Isolation Forest over ``feat/1`` (SPA-35).

Refitted from its recorded window, never loaded from a pickle; its hash covers the
parameters, the training features and the scikit-learn version, so the same inputs give
the same model and the same scores. A score is an uncalibrated review lead.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from uuid import UUID

import numpy as np
import sklearn
from sklearn.ensemble import IsolationForest

from spa.domain.anomaly_features import FEATURE_VERSION, Features


@dataclass(frozen=True, slots=True)
class Params:
    """The model's parameters.

    Attributes:
        seed (int): ``random_state``.
        n_estimators (int): Trees.
        max_samples (int): Rows per tree, capped at the training rows.
    """

    seed: int
    n_estimators: int
    max_samples: int


def _matrix(features: Mapping[UUID, Features]) -> np.ndarray:
    return np.array([f.vector() for f in features.values()], dtype=np.float64)


def feature_hash(features: Mapping[UUID, Features]) -> str:
    """Return the SHA-256 of a feature window, in its given order.

    Args:
        features (Mapping[UUID, Features]): The window.

    Returns:
        str: Hex digest over each id and its exact values.
    """
    digest = hashlib.sha256(FEATURE_VERSION.encode("ascii"))
    for key, f in features.items():
        digest.update(f"{key}:{','.join(v.hex() for v in f.vector())}\n".encode("ascii"))
    return digest.hexdigest()


def model_hash(params: Params, features: Mapping[UUID, Features]) -> str:
    """Return the model's identity.

    Args:
        params (Params): Its parameters.
        features (Mapping[UUID, Features]): Its training window.

    Returns:
        str: SHA-256 of the parameters, the feature hash and the scikit-learn version.
    """
    spec = {
        "params": asdict(params),
        "features": feature_hash(features),
        "sklearn": sklearn.__version__,
    }
    canonical = json.dumps(spec, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("ascii")).hexdigest()


class Model:
    """A fitted forest and its identity."""

    def __init__(self, forest: IsolationForest, params: Params, identity: str) -> None:
        """Wrap a fitted forest.

        Args:
            forest (IsolationForest): Fitted.
            params (Params): Its parameters.
            identity (str): Its model hash.
        """
        self._forest = forest
        self.params = params
        self.hash = identity

    def score(self, features: Mapping[UUID, Features]) -> dict[UUID, float]:
        """Score payments; higher is more unusual.

        Args:
            features (Mapping[UUID, Features]): Scoreable payments.

        Returns:
            dict[UUID, float]: Per payment, in the given order.
        """
        if not features:
            return {}
        values = -self._forest.score_samples(_matrix(features))
        return {k: float(v) for k, v in zip(features, values, strict=True)}


def fit(features: Mapping[UUID, Features], seed: int, n_estimators: int, max_samples: int) -> Model:
    """Fit the forest on a window.

    Args:
        features (Mapping[UUID, Features]): The training window, in canonical order.
        seed (int): ``random_state``.
        n_estimators (int): Trees.
        max_samples (int): Rows per tree; capped at the window's size.

    Returns:
        Model: The fitted model.

    Raises:
        ValueError: The window is empty.
    """
    if not features:
        raise ValueError("an empty training window")
    params = Params(seed, n_estimators, max_samples)
    forest = IsolationForest(
        n_estimators=n_estimators,
        max_samples=min(max_samples, len(features)),
        random_state=seed,
        n_jobs=1,
    )
    forest.fit(_matrix(features))
    return Model(forest, params, model_hash(params, features))
