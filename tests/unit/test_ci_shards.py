"""The CI test split: every test file in exactly one shard, every test run exactly once."""

from pathlib import Path

import pytest
from scripts.ci import shards

ROOT = Path(__file__).resolve().parents[2]


def _junit(path: Path, *cases: tuple[str, str]) -> Path:
    body = "".join(f'<testcase classname="{c}" name="{n}" time="0.1"/>' for c, n in cases)
    path.write_text(f'<testsuites><testsuite name="pytest">{body}</testsuite></testsuites>')
    return path


def test_every_listed_file_exists_once_and_is_an_integration_test() -> None:
    listed = [f for files in shards.INTEGRATION.values() for f in files]
    assert len(listed) == len(set(listed))
    assert all(f.startswith("tests/integration/") and (ROOT / f).is_file() for f in listed)
    assert shards.DEFAULT not in shards.INTEGRATION


def test_the_shards_partition_every_test_file() -> None:
    found = shards.test_files(ROOT)
    assigned = [f for name in shards.names() for f in shards.files_for(name, found)]
    assert sorted(assigned) == sorted(found)
    assert "tests/unit/test_ci_shards.py" in shards.files_for(shards.DEFAULT, found)


def test_an_unlisted_file_goes_to_the_default_shard() -> None:
    found = ["tests/integration/db/test_cases_api.py", "tests/integration/test_brand_new.py"]
    assert shards.files_for(shards.DEFAULT, found) == ["tests/integration/test_brand_new.py"]
    assert all("test_brand_new" not in f for n in shards.INTEGRATION
               for f in shards.files_for(n, found))  # fmt: skip


def test_an_unknown_shard_is_refused() -> None:
    with pytest.raises(SystemExit):
        shards.files_for("integration-9", [])


def test_a_collected_id_matches_its_junit_case() -> None:
    assert shards.junit_key("tests/unit/test_x.py::TestA::test_b[p-1]") == (
        "tests.unit.test_x.TestA",
        "test_b[p-1]",
    )
    assert shards.junit_key("tests/db/test_c.py::test_d[ARRAY[]::text[]]") == (
        "tests.db.test_c",
        "test_d[ARRAY[]::text[]]",
    )


def test_exactly_once_passes_and_reports_missed_and_repeated_tests(tmp_path: Path) -> None:
    collected = ["tests/unit/test_x.py::test_a", "tests/unit/test_x.py::test_b"]
    one = _junit(tmp_path / "one.xml", ("tests.unit.test_x", "test_a"))
    two = _junit(tmp_path / "two.xml", ("tests.unit.test_x", "test_b"))
    assert shards.exactly_once(collected, [one, two]) == []

    again = _junit(tmp_path / "again.xml", ("tests.unit.test_x", "test_a"))
    problems = shards.exactly_once(collected, [one, again])
    assert problems == [
        "not run: tests.unit.test_x::test_b",
        "run 2 times: tests.unit.test_x::test_a",
    ]


def test_exactly_once_fails_on_no_reports() -> None:
    assert shards.exactly_once(["tests/unit/test_x.py::test_a"], []) == [
        "no shard reports",
        "not run: tests.unit.test_x::test_a",
    ]
