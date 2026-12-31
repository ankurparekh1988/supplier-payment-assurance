from pathlib import Path
from uuid import UUID

import pytest

from spa.domain import anomaly_features as feat
from spa.domain import duplicates as dup
from spa.domain.anomaly_features import Payment
from spa.ml import frozen, planted
from spa.ml.data import Data
from tests.unit.ml import background

SPEC = Path(__file__).parents[2] / "fixtures" / "anomaly" / "frozen" / "spec.json"


@pytest.fixture(scope="session")
def rows() -> list[Payment]:
    return background.generate()


@pytest.fixture(scope="session")
def data(rows: list[Payment]) -> Data:
    return background.data(rows)


@pytest.fixture(scope="session")
def frozen_dir(data: Data, tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("frozen")
    frozen.freeze(SPEC, data, out)
    return out


@pytest.fixture(scope="session")
def record(frozen_dir: Path, data: Data) -> frozen.Frozen:
    return frozen.read_frozen(frozen_dir, frozen.frozen_hash(frozen_dir), data)


@pytest.fixture(scope="session")
def split_features(
    rows: list[Payment], record: frozen.Frozen
) -> dict[str, dict[UUID, feat.Features | feat.Unscored]]:
    """Each split's month features over the real rows and that split's plants alone."""
    leeds = dup.POLICIES["leeds-spending"]
    return {
        s.name: feat.features(leeds, rows + record.plants[s.name], background.slots(), s.month)
        for s in record.spec.splits
    }


@pytest.fixture(scope="session")
def windows(
    rows: list[Payment],
    record: frozen.Frozen,
    split_features: dict[str, dict[UUID, feat.Features | feat.Unscored]],
) -> dict[str, dict[UUID, feat.Features]]:
    """Each split's scoreable targets: its own month and third."""
    out = {}
    for s in record.spec.splits:
        found = split_features[s.name]
        targets = planted.targets(rows + record.plants[s.name], s, record.allocation)
        out[s.name] = {k: f for k in targets if isinstance(f := found[k], feat.Features)}
    return out
