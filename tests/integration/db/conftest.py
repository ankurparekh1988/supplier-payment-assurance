from collections.abc import Iterator

import pytest

from tests.integration.db import seed
from tests.integration.db.support import (
    Cluster,
    connect,
    migrate,
    new_passwords,
    provision_database,
    recreate_database,
    require_disposable_cluster,
    run,
)

DATABASE = "spa_rls_it"


async def _seed(cluster: Cluster) -> None:
    async with connect(cluster, "admin") as connection, connection.begin():
        await seed.insert(connection)


@pytest.fixture(scope="session")
def cluster() -> Iterator[Cluster]:
    """A fresh database: provisioned, migrated through the CLI, then seeded."""
    run(require_disposable_cluster())
    created = Cluster(database=DATABASE, passwords=new_passwords())
    run(recreate_database(DATABASE))
    run(provision_database(created, DATABASE))
    result = migrate(created, "upgrade", "head")
    assert result.returncode == 0, result.stderr
    run(_seed(created))
    yield created
