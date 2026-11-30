import pytest

from tests.integration.db.support import disposable_problem

LOCAL = "postgresql+asyncpg://spa:pw@127.0.0.1:5432/spa"
FRESH = {"postgres", "template0", "template1", "spa"}


def test_a_fresh_local_cluster_with_opt_in_is_accepted() -> None:
    assert disposable_problem(LOCAL, "1", FRESH | {"spa_rls_it", "spa_migrate_it"}) is None


@pytest.mark.parametrize(
    ("url", "opted_in", "databases", "reason"),
    [
        (LOCAL, None, FRESH, "SPA_TEST_CLUSTER_DISPOSABLE=1"),
        (LOCAL, "yes", FRESH, "SPA_TEST_CLUSTER_DISPOSABLE=1"),
        ("postgresql+asyncpg://spa:pw@db.example.com/spa", "1", FRESH, "non-loopback"),
        (LOCAL, "1", FRESH | {"payroll"}, "other databases ['payroll']"),
    ],
)
def test_anything_else_is_refused(
    url: str, opted_in: str | None, databases: set[str], reason: str
) -> None:
    problem = disposable_problem(url, opted_in, databases)
    assert problem is not None and reason in problem
