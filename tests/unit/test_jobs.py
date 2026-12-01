"""The jobs entry point's exit status: what a scheduler sees."""

import pytest

from spa import jobs


def _quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(jobs, "log_to_stderr", lambda: None)


@pytest.mark.parametrize("status", [0, 1])
def test_the_exit_status_is_the_runs(monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    _quiet(monkeypatch)

    async def finished(command: str, once: bool, startup: bool) -> int:
        return status

    monkeypatch.setattr(jobs, "_run", finished)
    assert jobs.main(["dispatch"]) == status


def test_an_error_exits_nonzero_and_logs_only_its_class(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    _quiet(monkeypatch)

    async def broken(command: str, once: bool, startup: bool) -> int:
        raise ConnectionError("detail-marker-7f3a")  # stands in for connection details

    monkeypatch.setattr(jobs, "_run", broken)
    assert jobs.main(["prune"]) == 1
    assert "outbox.job_failed command=prune error=ConnectionError" in caplog.text
    assert "detail-marker-7f3a" not in caplog.text
