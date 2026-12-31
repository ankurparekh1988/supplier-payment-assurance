"""Split the test suite across CI jobs, and prove every test ran exactly once.

Usage:
    python -m scripts.ci.shards files SHARD
    python -m scripts.ci.shards check COLLECTED JUNIT...

``files`` prints the test files one shard runs. Integration files are listed below; every
other test file, including a new integration file nobody has listed yet, runs in the
default shard. ``check`` compares the node IDs from one ``pytest --collect-only -q`` run
with the shards' JUnit reports and fails on a test that ran zero times or more than once.

The lists are balanced by hand from measured per-file times (seconds, 2,394 tests on
GitHub's ubuntu-24.04 runner) and re-balanced at review gates, not on every change.
"""

import sys
import xml.etree.ElementTree as ET
from collections import Counter
from collections.abc import Iterable, Sequence
from pathlib import Path
from typing import Final

DEFAULT: Final = "unit"
"""Unit and architecture tests, the static checks, and any test file not listed below."""

INTEGRATION: Final[dict[str, tuple[str, ...]]] = {
    "integration-1": (  # 140.0 s
        "tests/integration/db/test_cases_api.py",  # 94.6
        "tests/integration/db/test_ingest.py",  # 12.2
        "tests/integration/db/test_suppliers.py",  # 9.4
        "tests/integration/test_storage_queue.py",  # 8.1
        "tests/integration/db/test_outbox_dispatch.py",  # 6.2
        "tests/integration/db/test_conformance.py",  # 2.5
        "tests/integration/db/test_window_recovery_outbox.py",  # 2.5
        "tests/integration/db/test_window_admission.py",  # 2.4
        "tests/integration/db/test_template_behaviour.py",  # 1.0
        "tests/integration/test_checkpoint_store.py",  # 0.5
        "tests/integration/db/test_bootstrap.py",  # 0.2
        "tests/integration/db/test_seed_member.py",  # 0.2
        "tests/integration/db/test_anomaly_store.py",  # 46.0 in CI; moved off unit
        "tests/integration/db/test_anomaly_schema.py",  # 13.8 in CI; moved off unit
    ),
    "integration-2": (  # 140.1 s
        "tests/integration/db/test_migrations.py",  # 73.0
        "tests/integration/db/test_investigations.py",  # 41 locally; timed in CI next gate
        "tests/integration/db/test_cases_adverse.py",  # 19.8
        "tests/integration/db/test_checkpoint.py",  # 13.7
        "tests/integration/db/test_outbox_worker.py",  # 11.2
        "tests/integration/db/test_staging_retention.py",  # 6.8
        "tests/integration/db/test_window_recovery_cases.py",  # 5.1
        "tests/integration/db/test_maintain.py",  # 4.5
        "tests/integration/db/test_window_ops.py",  # 2.4
        "tests/integration/db/test_audit.py",  # 1.2
        "tests/integration/test_readiness_postgres.py",  # 1.2
        "tests/integration/db/test_qualify.py",  # 0.7
        "tests/integration/db/test_constraints.py",  # 0.5
        "tests/integration/db/test_live_execution.py",  # ~110 locally; moved off unit
        "tests/integration/db/test_anomaly_cases_api.py",  # 141.0 in CI; moved off unit
    ),
    "integration-3": (  # 140.0 s
        "tests/integration/db/test_cases_schema.py",  # 26.8
        "tests/integration/db/test_cases_build.py",  # 23.9
        "tests/integration/db/test_duplicates.py",  # 23.4
        "tests/integration/db/test_synthetic_pipeline.py",  # 17.8
        "tests/integration/db/test_normalize.py",  # 14.7
        "tests/integration/db/test_auth_api.py",  # 10.4
        "tests/integration/db/test_synthetic_provenance.py",  # 7.7
        "tests/integration/db/test_statistics.py",  # 5.0
        "tests/integration/db/test_outbox_recovery_api.py",  # 4.0
        "tests/integration/db/test_case_guard_cost.py",  # 2.4
        "tests/integration/db/test_window_state.py",  # 1.6
        "tests/integration/db/test_provision.py",  # 1.1
        "tests/integration/db/test_context.py",  # 0.6
        "tests/integration/db/test_isolation.py",  # 0.4
        "tests/integration/db/test_db_auth.py",  # 0.0
        "tests/integration/db/test_case_file_recovery.py",  # ~156 locally; moved off unit
        "tests/integration/db/test_agent_check.py",  # ~85 locally; moved off unit
    ),
}


def names() -> list[str]:
    """Return every shard name, the default first.

    Returns:
        The shard names.
    """
    return [DEFAULT, *INTEGRATION]


def test_files(root: Path) -> list[str]:
    """Return every test file pytest collects under ``tests/``, as POSIX paths from ``root``.

    Args:
        root: The repository root.

    Returns:
        The sorted test file paths.
    """
    return sorted(p.relative_to(root).as_posix() for p in (root / "tests").rglob("test_*.py"))


def files_for(shard: str, found: Sequence[str]) -> list[str]:
    """Return the test files one shard runs.

    Args:
        shard: A name from ``names()``.
        found: Every test file in the repository.

    Returns:
        The shard's files; for the default shard, every file no other shard lists.

    Raises:
        SystemExit: The shard is unknown.
    """
    if shard in INTEGRATION:
        return list(INTEGRATION[shard])
    if shard != DEFAULT:
        raise SystemExit(f"unknown shard {shard!r}; expected one of {names()}")
    listed = {f for files in INTEGRATION.values() for f in files}
    return [f for f in found if f not in listed]


def junit_key(node_id: str) -> tuple[str, str]:
    """Return the JUnit ``(classname, name)`` pytest writes for a collected node ID.

    Args:
        node_id: For example ``tests/unit/test_x.py::TestA::test_b[p]``.

    Returns:
        For example ``("tests.unit.test_x.TestA", "test_b[p]")``.
    """
    # Parameter IDs may hold "::" themselves (``ARRAY[]::text[]``), so split before them.
    head, bracket, params = node_id.partition("[")
    path, *scopes, name = head.split("::")
    module = path.removesuffix(".py").replace("/", ".")
    return ".".join([module, *scopes]), name + bracket + params


def _ran(reports: Iterable[Path]) -> Counter[tuple[str, str]]:
    ran: Counter[tuple[str, str]] = Counter()
    for report in reports:
        for case in ET.parse(report).getroot().iter("testcase"):  # noqa: S314 - CI's own reports
            ran[(case.get("classname", ""), case.get("name", ""))] += 1
    return ran


def exactly_once(collected: Sequence[str], reports: Sequence[Path]) -> list[str]:
    """Compare the collected tests with the tests the shards ran.

    Args:
        collected: Node IDs from one ``pytest --collect-only -q`` run of the whole suite.
        reports: Every shard's JUnit report.

    Returns:
        One line per problem; empty when every collected test ran exactly once.
    """
    expected = {junit_key(n) for n in collected}
    ran = _ran(reports)
    problems = [] if reports else ["no shard reports"]
    problems += [f"not run: {c}::{n}" for c, n in sorted(expected - ran.keys())]
    problems += [f"not collected: {c}::{n}" for c, n in sorted(ran.keys() - expected)]
    problems += [f"run {k} times: {c}::{n}" for (c, n), k in sorted(ran.items()) if k > 1]
    return problems


def _collected(listing: Path) -> list[str]:
    # ``--collect-only -q`` prints one node ID per line, then a blank line and a summary.
    lines = listing.read_text(encoding="utf-8").splitlines()
    return [line for line in lines if "::" in line]


def main(argv: Sequence[str]) -> int:
    """Run the command line.

    Args:
        argv: The arguments after the program name.

    Returns:
        The exit status.
    """
    match argv:
        case ["files", shard]:
            print("\n".join(files_for(shard, test_files(Path.cwd()))))
            return 0
        case ["check", listing, *reports]:
            collected = _collected(Path(listing))
            problems = exactly_once(collected, [Path(r) for r in reports])
            for problem in problems:
                print(problem)
            print(f"{len(collected)} collected, {len(reports)} shard reports, "
                  f"{len(problems)} problems")  # fmt: skip
            return 1 if problems or not collected else 0
    print(__doc__)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
