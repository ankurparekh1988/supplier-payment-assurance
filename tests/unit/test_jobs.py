"""The jobs entry point: its arguments, its settings, and what a scheduler sees."""

from datetime import date
from uuid import UUID

import pytest

from spa import jobs
from spa.app.lifecycle import Job, RunMode, WindowState, allowed
from spa.settings import DatabaseJobSettings


def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "log_to_stderr", lambda: None)


@pytest.mark.parametrize("status", [0, 1])
def test_the_exit_status_is_the_runs(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _quiet(monkeypatch)

    async def finished(args: object) -> int:
        return status

    monkeypatch.setattr(jobs, "_run", finished)
    assert jobs.main(["dispatch"]) == status


def test_an_error_exits_nonzero_and_logs_only_its_class(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _quiet(monkeypatch)

    async def broken(args: object) -> int:
        raise ConnectionError("detail-marker-7f3a")  # stands in for connection details

    monkeypatch.setattr(jobs, "_run", broken)
    assert jobs.main(["prune"]) == 1
    assert "outbox.job_failed command=prune error=ConnectionError" in caplog.text
    assert "detail-marker-7f3a" not in caplog.text


TENANT = "00000000-0000-4000-8000-0000000008a1"
DB_URL = "postgresql+asyncpg://spa_worker@localhost/spa"


def test_ingest_arguments_are_parsed() -> None:
    args = jobs.parse_args(["ingest", "leeds", "--tenant", TENANT, "--period", "2026-09"])
    assert (args.source, args.tenant, args.period, args.force_fetch) == (
        "leeds",
        UUID(TENANT),
        date(2026, 9, 1),
        False,
    )
    assert jobs.parse_args([*_ingest(), "--force-fetch"]).force_fetch is True


def _ingest() -> list[str]:
    return ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-09"]


@pytest.mark.parametrize(
    "argv",
    [
        ["ingest", "leeds", "--period", "2026-09"],  # no tenant
        ["ingest", "leeds", "--tenant", TENANT],  # no period
        ["ingest", "--tenant", TENANT, "--period", "2026-09"],  # no source
        ["ingest", "kent", "--tenant", TENANT, "--period", "2026-09"],  # not available (K1)
        ["ingest", "leeds", "--tenant", TENANT.upper(), "--period", "2026-09"],
        ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-9"],
        ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-13"],
        ["ingest", "leeds", "--tenant", TENANT, "--period", "2026-09-01"],
        ["prune", "--tenant", TENANT],  # ingest options elsewhere
        ["consume", "--force-fetch"],
    ],
)
def test_bad_arguments_are_refused(argv: list[str]) -> None:
    with pytest.raises(SystemExit) as caught:
        jobs.parse_args(argv)
    assert caught.value.code == 2


@pytest.mark.parametrize("status", [0, 1])
def test_an_import_run_sets_the_exit_status(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _quiet(monkeypatch)
    seen: list[str] = []

    async def finished(args: object) -> int:
        seen.append(getattr(args, "command", ""))
        return status

    monkeypatch.setattr(jobs, "_run", finished)
    assert jobs.main(_ingest()) == status and seen == ["ingest"]


def test_prune_and_ingest_need_no_queue_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ("SPA_QUEUE_CONNECTION", "SPA_ENVELOPE_KEY"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("SPA_DATABASE_URL", DB_URL)
    monkeypatch.setenv("SPA_WINDOW_STATE", "local-open")
    assert DatabaseJobSettings().window_state == "local-open"


def test_ingestion_runs_only_in_an_open_window_never_at_startup() -> None:
    assert allowed(WindowState.OPEN, RunMode.NORMAL, Job.INGEST)
    for state in (WindowState.RESTORING, WindowState.CLOSING, WindowState.CLOSED):
        assert not allowed(state, RunMode.NORMAL, Job.INGEST)
    for state in WindowState:
        assert not allowed(state, RunMode.STARTUP, Job.INGEST)
