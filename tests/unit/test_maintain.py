"""The maintenance command's target checks and entry point: a configuration that could
reach another endpoint is refused before any engine exists, and refusals exit 1 without
logging the connection."""

import logging
from typing import Any, NoReturn

import pytest
from sqlalchemy.engine import URL, make_url

import spa.main
from spa.db import maintain
from spa.db.maintain import MaintenanceRefusedError, Target

TARGET = Target("127.0.0.1", 5432, "spa")
OWNER_URL = make_url("postgresql+asyncpg://spa_migrator:never-shown-2@127.0.0.1:5432/spa")


@pytest.mark.parametrize(
    "target",
    [
        "db.example.com:5432/spa",  # not loopback
        "127.0.0.1:5433/spa",  # the same database name on another port
        "127.0.0.1:5432/other",  # another database
        "127.0.0.1:70000/spa",  # not a port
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


def test_query_parameters_in_the_configuration_exit_1_without_logging_them(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(spa.main, "log_to_stderr", lambda: None)
    monkeypatch.setenv(
        "SPA_MIGRATOR_DATABASE_URL",
        "postgresql+asyncpg://spa_migrator@127.0.0.1:5432/spa?host=10.0.0.5",
    )
    monkeypatch.setenv("SPA_MIGRATOR_DATABASE_PASSWORD", "never-logged-1")
    with caplog.at_level(logging.INFO):
        assert maintain.main(["--stage", "normalize", "--target", "127.0.0.1:5432/spa"]) == 1
    assert "maintain.refused stage=normalize" in caplog.text
    assert "10.0.0.5" not in caplog.text and "never-logged-1" not in caplog.text


@pytest.fixture
def no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    def created(*_: Any, **__: Any) -> NoReturn:
        raise AssertionError("an engine was created")

    monkeypatch.setattr(maintain, "create_async_engine", created)


@pytest.mark.parametrize(
    "url",
    [
        # The authority matches the target; the driver would take the query's endpoint.
        OWNER_URL.update_query_dict({"host": "10.0.0.5"}),
        OWNER_URL.update_query_dict({"port": "6432"}),
        OWNER_URL.update_query_dict({"host": "127.0.0.1:5432,10.0.0.5:5432"}),  # multihost
        OWNER_URL.update_query_pairs([("host", "127.0.0.1:5432"), ("host", "10.0.0.5:5432")]),
        OWNER_URL.update_query_dict({"ssl": "disable"}),  # none is needed, so none is accepted
        OWNER_URL.set(drivername="postgresql+psycopg"),  # another driver's rules
        # No port: the driver would choose it (from the environment, say).
        make_url("postgresql+asyncpg://spa_migrator:never-shown-2@127.0.0.1/spa"),
    ],
)
async def test_a_configuration_that_could_reach_another_endpoint_is_refused_before_connecting(
    no_engine: None, url: URL
) -> None:
    with pytest.raises(MaintenanceRefusedError) as refused:
        await maintain.maintain("normalize", TARGET, url)
    assert "10.0.0.5" not in str(refused.value) and "never-shown-2" not in str(refused.value)


@pytest.mark.parametrize(
    "target",
    [
        Target("10.0.0.5", 5432, "spa"),  # not loopback, though the configuration agrees
        Target("127.0.0.1", 0, "spa"),
        Target("127.0.0.1", 65536, "spa"),
        Target("127.0.0.1", 5432, ""),
    ],
)
async def test_a_target_built_without_the_parser_is_checked_too(
    no_engine: None, target: Target
) -> None:
    url = OWNER_URL.set(host=target.host, port=target.port, database=target.database)
    with pytest.raises(MaintenanceRefusedError):
        await maintain.maintain("normalize", target, url)
