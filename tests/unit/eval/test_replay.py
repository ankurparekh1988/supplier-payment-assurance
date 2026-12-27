"""CI replays every committed Dev Evaluation run set offline: its summary must still hold."""

import re
from pathlib import Path

from scripts.eval import summarize

ROOT = Path(__file__).resolve().parents[3]
RUN_SETS = sorted(p.parent for p in (ROOT / "tests/fixtures/eval/dev").glob("*/summary.txt"))
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def test_every_committed_run_set_replays_to_its_summary() -> None:
    # None yet before the first hosted run; each one committed after it is replayed here.
    for run_set in RUN_SETS:
        fixtures = sorted(run_set.glob("E*.json"))
        assert fixtures, f"{run_set.name}: a summary with no fixtures"
        for path in fixtures:
            assert not _UUID.search(path.read_text(encoding="utf-8")), f"{path.name} holds an ID"
        summary = (run_set / "summary.txt").read_text(encoding="utf-8")
        assert summarize.summary(run_set) == summary, run_set.name


def test_the_summarize_command_writes_what_ci_replays(tmp_path: Path) -> None:
    import json

    from spa.eval.expectations import load
    from tests.unit.eval.fixture import fixture

    (tmp_path / "E1.json").write_text(json.dumps(fixture(load())))
    assert summarize.main([str(tmp_path)]) == 0
    assert (tmp_path / "summary.txt").read_text() == summarize.summary(tmp_path)
    assert "successful drafts: 1 of 3 cases" in (tmp_path / "summary.txt").read_text()
    assert summarize.main([str(tmp_path / "empty")]) == 2


def test_a_frozen_case_without_a_fixture_is_reported_not_attempted(tmp_path: Path) -> None:
    import json

    from spa.eval.expectations import load
    from tests.unit.eval.fixture import fixture

    (tmp_path / "E1.json").write_text(json.dumps(fixture(load())))
    text = summarize.summary(tmp_path)
    assert "successful drafts: 1 of 3 cases" in text
    assert "attacks attempted: 0; not attempted: 1" in text
    assert "E2 failures=not_attempted" in text and "E3 failures=not_attempted" in text


def test_a_fixture_filed_under_another_case_is_refused(tmp_path: Path) -> None:
    import json

    import pytest

    from spa.eval.expectations import load
    from tests.unit.eval.fixture import fixture

    (tmp_path / "E2.json").write_text(json.dumps(fixture(load(), "E1")))
    with pytest.raises(ValueError):
        summarize.summary(tmp_path)
