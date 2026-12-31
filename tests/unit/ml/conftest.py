from pathlib import Path

import pytest

from spa.domain.anomaly_features import Payment
from spa.ml import frozen
from tests.unit.ml import background

SPEC = Path(__file__).parents[2] / "fixtures" / "anomaly" / "frozen" / "spec.json"


@pytest.fixture(scope="session")
def rows() -> list[Payment]:
    return background.generate()


@pytest.fixture(scope="session")
def frozen_dir(rows: list[Payment], tmp_path_factory: pytest.TempPathFactory) -> Path:
    out = tmp_path_factory.mktemp("frozen")
    frozen.freeze(SPEC, rows, out)
    return out


@pytest.fixture(scope="session")
def record(frozen_dir: Path) -> frozen.Frozen:
    return frozen.read_frozen(frozen_dir, frozen.frozen_hash(frozen_dir))
