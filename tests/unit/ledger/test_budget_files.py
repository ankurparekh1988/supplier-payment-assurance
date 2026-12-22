"""Every committed budget file parses under the ledger's own rules."""

from pathlib import Path

import pytest
import yaml

from spa.app.spend_owner import parse_budget

BUDGETS = sorted((Path(__file__).parents[3] / "ops" / "budget").glob("*.yaml"))


def test_budget_directory_has_files() -> None:
    assert BUDGETS


@pytest.mark.parametrize("path", BUDGETS, ids=lambda p: p.name)
def test_committed_budget_file_parses(path: Path) -> None:
    data = yaml.safe_load(path.read_text(encoding="utf-8"))
    file = parse_budget(data, blob="committed")
    # The file name is the month it opens, or that month's top-up.
    assert path.stem.split("-topup-")[0] == file.month
