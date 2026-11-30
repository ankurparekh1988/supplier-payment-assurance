"""Suite-wide guard: when integration is required, nothing may be skipped."""

import os

import pytest


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    if os.environ.get("SPA_REQUIRE_INTEGRATION") != "1":
        return
    reporter = session.config.pluginmanager.get_plugin("terminalreporter")
    skipped = reporter.stats.get("skipped", []) if reporter else []
    if skipped:
        print(f"\n{len(skipped)} test(s) skipped while SPA_REQUIRE_INTEGRATION=1")
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
