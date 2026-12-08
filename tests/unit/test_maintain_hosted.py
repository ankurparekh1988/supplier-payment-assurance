"""Hosted maintenance binds to exactly the server the deployment outputs name.

Connectivity, the Entra login, the denial of anything else and a bounded run are proven
on the real server in an authorized window; here, everything that must refuse before an
engine exists.
"""

import json
from pathlib import Path
from typing import Any, NoReturn
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from spa.db import maintain
from spa.db.auth import DatabaseAuth, DatabaseAuthMode, DatabaseTarget
from spa.db.maintain import HostedTarget, MaintenanceRefusedError, load_hosted_target
from spa.domain.ids import new_epoch

SERVER_ID = (
    "/subscriptions/00000000-0000-4000-8000-000000000001/resourceGroups/rg-spa-dev-uks/"
    "providers/Microsoft.DBforPostgreSQL/flexibleServers/pg-spa-dev"
)
FQDN = "pg-spa-dev.postgres.database.azure.com"
EPOCH = new_epoch()
OIDC = DatabaseAuth(
    DatabaseAuthMode.ENTRA_OIDC,
    client_id="0a000000-0000-4000-8000-00000000000b",
    tenant_id="0c000000-0000-4000-8000-00000000000d",
)
TARGET = HostedTarget(SERVER_ID, FQDN, 5432, "spa", EPOCH)
URL = make_url(f"postgresql+asyncpg://spa_migrator@{FQDN}:5432/spa")


def _outputs(tmp_path: Path, **changes: Any) -> Path:
    values = {
        "server_id": SERVER_ID,
        "fqdn": FQDN,
        "port": 5432,
        "database": "spa",
        "epoch": str(EPOCH),
    } | changes
    path = tmp_path / "outputs.json"
    path.write_text(json.dumps({k: v for k, v in values.items() if v is not None}))
    return path


def test_the_outputs_file_names_the_target(tmp_path: Path) -> None:
    assert load_hosted_target(_outputs(tmp_path)) == TARGET


@pytest.mark.parametrize(
    "changes",
    [
        {"fqdn": "pg-other.postgres.database.azure.com"},  # not the server the id names
        {"fqdn": "pg-spa-dev.example.com"},
        {"server_id": SERVER_ID.replace("flexibleServers", "servers")},
        {"server_id": "pg-spa-dev"},
        {"port": 5433},
        {"port": "5432"},
        {"database": ""},
        {"database": "spa;drop"},
        {"epoch": str(uuid4())},  # not a window epoch (version 7)
        {"epoch": None},
        {"extra": "anything"},  # nothing unexpected is accepted
    ],
)
def test_anything_else_in_the_outputs_is_refused(tmp_path: Path, changes: dict[str, Any]) -> None:
    with pytest.raises(MaintenanceRefusedError):
        load_hosted_target(_outputs(tmp_path, **changes))


@pytest.fixture
def no_engine(monkeypatch: pytest.MonkeyPatch) -> None:
    def created(*_: Any, **__: Any) -> NoReturn:
        raise AssertionError("an engine was created")

    monkeypatch.setattr(maintain, "create_async_engine", created)


@pytest.mark.parametrize(
    ("url", "auth"),
    [
        (URL.set(host="pg-other.postgres.database.azure.com"), OIDC),
        # The driver's default isn't a confirmed port (URL.set(port=None) keeps the port).
        (make_url(f"postgresql+asyncpg://spa_migrator@{FQDN}/spa"), OIDC),
        (URL.set(database="postgres"), OIDC),
        (URL.set(query={"host": "10.0.0.5"}), OIDC),
        (URL.set(drivername="postgresql+psycopg"), OIDC),
        (URL.set(password="never-shown"), OIDC),
        (URL, DatabaseAuth(DatabaseAuthMode.PASSWORD, "never-shown")),
        (
            URL,
            DatabaseAuth(DatabaseAuthMode.ENTRA_MI, client_id=OIDC.client_id),
        ),  # not the worker's
    ],
)
async def test_a_configuration_that_isnt_exactly_the_target_is_refused_before_connecting(
    no_engine: None, url: Any, auth: DatabaseAuth
) -> None:
    with pytest.raises(MaintenanceRefusedError) as refused:
        await maintain.maintain_hosted("normalize", TARGET, DatabaseTarget(url), auth)
    assert "never-shown" not in str(refused.value) and "10.0.0.5" not in str(refused.value)


def test_hosted_and_local_targets_are_exclusive(monkeypatch: pytest.MonkeyPatch) -> None:
    with pytest.raises(SystemExit):
        maintain.main(["--stage", "normalize", "--target", "127.0.0.1:5432/spa", "--hosted", "x"])


def test_the_local_target_refuses_an_entra_configuration(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setenv(
        "SPA_MIGRATOR_DATABASE_URL", "postgresql+asyncpg://spa_migrator@127.0.0.1:5432/spa"
    )
    monkeypatch.setenv("SPA_MIGRATOR_DATABASE_AUTH", "entra-oidc")
    monkeypatch.setenv("SPA_MIGRATOR_AZURE_CLIENT_ID", OIDC.client_id or "")
    monkeypatch.setenv("SPA_MIGRATOR_AZURE_TENANT_ID", OIDC.tenant_id or "")
    assert maintain.main(["--stage", "normalize", "--target", "127.0.0.1:5432/spa"]) == 1
    assert "password" in caplog.text
