from typing import Any

import pytest
from sqlalchemy import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from tests.integration.db import support
from tests.integration.db.support import inventory_problem, target_problem

LOCAL = "postgresql+asyncpg://spa:pw@127.0.0.1:5432/spa"
FRESH = {"postgres", "template0", "template1", "spa"}
OVERRIDE = "postgresql+asyncpg://spa:pw@127.0.0.1:5432/spa?host=remote.example:5432"


def test_a_fresh_local_cluster_with_opt_in_is_accepted() -> None:
    assert target_problem(LOCAL, "1") is None
    assert inventory_problem(LOCAL, FRESH | {"spa_rls_it", "spa_migrate_it"}) is None


@pytest.mark.parametrize(
    ("url", "opted_in", "reason"),
    [
        (LOCAL, None, "SPA_TEST_CLUSTER_DISPOSABLE=1"),
        (LOCAL, "yes", "SPA_TEST_CLUSTER_DISPOSABLE=1"),
        ("postgresql+asyncpg://spa:pw@db.example.com/spa", "1", "non-loopback"),
        ("postgresql+asyncpg://spa:pw@/spa", "1", "non-loopback host (None)"),
        (OVERRIDE, "1", "query parameters (host)"),
        (LOCAL + "?ssl=disable", "1", "query parameters (ssl)"),
    ],
)
def test_an_unsafe_target_is_refused(url: str, opted_in: str | None, reason: str) -> None:
    problem = target_problem(url, opted_in)
    assert problem is not None and reason in problem


def test_a_host_override_would_otherwise_reach_another_host() -> None:
    # Why query parameters are refused: the authority says loopback, the driver doesn't.
    # Creating an engine doesn't connect; this only asks the dialect what it would use.
    url = make_url(OVERRIDE)
    dialect = create_async_engine(url).sync_engine.dialect
    _, kwargs = dialect.create_connect_args(url)
    assert url.host == "127.0.0.1" and kwargs["host"] == "remote.example"


def test_a_cluster_with_other_databases_is_refused() -> None:
    problem = inventory_problem(LOCAL, FRESH | {"payroll"})
    assert problem is not None and "other databases ['payroll']" in problem


@pytest.mark.parametrize(
    ("url", "opted_in"),
    [(LOCAL, None), ("postgresql+asyncpg://spa:pw@db.example.com/spa", "1"), (OVERRIDE, "1")],
)
async def test_a_refused_target_is_never_connected_to(
    monkeypatch: pytest.MonkeyPatch, url: str, opted_in: str | None
) -> None:
    attempts: list[Any] = []

    def no_engine(*args: Any, **kwargs: Any) -> None:
        attempts.append(args)
        raise AssertionError("an engine was created")

    monkeypatch.setattr(support, "ADMIN_URL", url)
    monkeypatch.setattr(support, "create_async_engine", no_engine)
    if opted_in is None:
        monkeypatch.delenv("SPA_TEST_CLUSTER_DISPOSABLE", raising=False)
    else:
        monkeypatch.setenv("SPA_TEST_CLUSTER_DISPOSABLE", opted_in)
    with pytest.raises(pytest.fail.Exception, match="refused"):
        await support.require_disposable_cluster()
    assert attempts == []


def test_a_printed_cluster_or_fixture_never_shows_a_password() -> None:
    from tests.integration.db.ingest_env import Env

    cluster = support.Cluster("spa_rls_it", {"spa_worker": "sentinel-password-value"})
    engine = create_async_engine(make_url(LOCAL).set(password="sentinel-password-value"))
    for printed in (repr(cluster), str(cluster), repr(Env(cluster, engine))):
        assert "sentinel-password-value" not in printed
        assert "spa_rls_it" in printed
