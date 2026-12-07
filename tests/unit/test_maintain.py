"""The maintenance command's entry point: refusals exit 1 and never log the connection."""

import logging

import pytest

import spa.main
from spa.db import maintain


@pytest.mark.parametrize(
    "target",
    [
        "db.example.com:5432/spa",  # not loopback
        "127.0.0.1:5433/spa",  # the same database name on another port
        "127.0.0.1:5432/other",  # another database
    ],
)
def test_a_refused_target_exits_1_without_logging_the_connection(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, target: str
) -> None:
    monkeypatch.setattr(spa.main, "log_to_stderr", lambda: None)
    monkeypatch.setenv(
        "SPA_MIGRATOR_DATABASE_URL", "postgresql+asyncpg://spa_migrator@127.0.0.1:5432/spa"
    )
    monkeypatch.setenv("SPA_MIGRATOR_DATABASE_PASSWORD", "never-logged-1")
    with caplog.at_level(logging.INFO):
        assert maintain.main(["--stage", "normalize", "--target", target]) == 1
    assert "maintain.refused stage=normalize" in caplog.text
    assert "never-logged-1" not in caplog.text and "postgresql" not in caplog.text


def test_the_stage_must_be_one_of_the_four() -> None:
    with pytest.raises(SystemExit):
        maintain.main(["--stage", "ingest", "--target", "127.0.0.1:5432/spa"])
