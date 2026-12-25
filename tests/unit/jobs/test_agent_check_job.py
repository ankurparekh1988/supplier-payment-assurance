"""The agent-check job: refuses before any database access until its subject is set."""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import pytest

from spa import jobs
from spa.agent_check import CheckReport
from spa.db.agent_qualify import qualify
from spa.db.window_state import Admission


def _run() -> int:
    return asyncio.run(jobs._run(jobs.parse_args(["agent-check"])))


@pytest.mark.parametrize("subject", [None, "", "A" * 64, "a" * 63])
def test_agent_check_without_a_subject_refuses_before_database_access(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, subject: str | None
) -> None:
    caplog.set_level(logging.INFO, logger="spa.jobs")
    if subject is None:
        monkeypatch.delenv("SPA_AGENT_CHECK_SUBJECT", raising=False)
    else:
        monkeypatch.setenv("SPA_AGENT_CHECK_SUBJECT", subject)

    def never(*args: Any, **kwargs: Any) -> Any:
        raise AssertionError("opened the database")

    monkeypatch.setattr(jobs, "DatabaseJobSettings", never)
    monkeypatch.setattr(jobs, "database_target", never)
    monkeypatch.setattr(jobs, "agent_engine", never)
    assert _run() == 2
    assert "agent_check.no_subject" in caplog.messages


@pytest.mark.parametrize(("ok", "status"), [(True, 0), (False, 1)])
def test_agent_check_runs_on_the_cache_off_agent_engine_with_normal_admission(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, ok: bool, status: int
) -> None:
    caplog.set_level(logging.INFO, logger="spa.jobs")
    monkeypatch.setenv("SPA_AGENT_CHECK_SUBJECT", "a" * 64)
    seen: dict[str, Any] = {}

    class Settings:
        window_state = "database"

        class database_url:  # noqa: N801
            @staticmethod
            def get_secret_value() -> str:
                return "postgresql+asyncpg://spa_worker@localhost/spa"

        def auth(self) -> object:
            return object()

    @asynccontextmanager
    async def target(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "target"

    class Engine:
        async def dispose(self) -> None:
            seen["disposed"] = True

    def engine(target: Any, *, admission: Any = None) -> Engine:
        seen["admission"] = admission
        return Engine()

    async def check(engine: Any, subject: str, qualify: Any, **kwargs: Any) -> CheckReport:
        seen["qualify"], seen["tenants"] = qualify, (kwargs["tenant"], kwargs["other_tenant"])
        seen["order"] = [*seen.get("order", []), "check"]
        return CheckReport(ok, ("subject",), {"members": 2})

    async def identity(engine: Any, role: str) -> None:
        seen["order"] = [*seen.get("order", []), f"identity:{role}"]

    monkeypatch.setattr(jobs, "require_identity", identity)
    monkeypatch.setattr(jobs, "DatabaseJobSettings", Settings)
    monkeypatch.setattr(jobs, "database_target", target)
    monkeypatch.setattr(jobs, "agent_engine", engine)
    monkeypatch.setattr(jobs, "agent_check", check)
    assert _run() == status
    assert seen["admission"] is Admission.NORMAL and seen["disposed"]
    assert seen["order"] == ["identity:spa_worker", "check"]  # the login, before any lookup
    assert seen["qualify"] is qualify  # injected from the jobs entry point only
    assert seen["tenants"] == jobs.CAMPAIGN_TENANTS
    assert [m for m in caplog.messages if m.startswith("agent_check ")] == [
        f"agent_check result={'ok' if ok else 'fail'} codes=subject members=2"
    ]


def test_agent_check_on_another_login_refuses_before_the_first_lookup(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPA_AGENT_CHECK_SUBJECT", "a" * 64)
    disposed: list[bool] = []

    class Settings:
        window_state = "database"

        class database_url:  # noqa: N801
            @staticmethod
            def get_secret_value() -> str:
                return "postgresql+asyncpg://spa_app@localhost/spa"

        def auth(self) -> object:
            return object()

    @asynccontextmanager
    async def target(*args: Any, **kwargs: Any) -> AsyncIterator[str]:
        yield "target"

    class Engine:
        async def dispose(self) -> None:
            disposed.append(True)

    async def wrong(engine: Any, role: str) -> None:
        raise RuntimeError(f"this job must connect as {role}")

    async def never(*args: Any, **kwargs: Any) -> CheckReport:
        raise AssertionError("looked up a subject on the wrong login")

    monkeypatch.setattr(jobs, "DatabaseJobSettings", Settings)
    monkeypatch.setattr(jobs, "database_target", target)
    monkeypatch.setattr(jobs, "agent_engine", lambda *a, **k: Engine())
    monkeypatch.setattr(jobs, "require_identity", wrong)
    monkeypatch.setattr(jobs, "agent_check", never)
    with pytest.raises(RuntimeError, match="spa_worker"):
        _run()
    assert disposed == [True]
