"""The Entra mapping for hosted provisioning: exact statements, refused before any runs.

Whether Azure accepts the label is proven on the real server in the hosted window.
"""

from typing import Any

import pytest
from pydantic import ValidationError

from spa.db.provision import ProvisionError, label_entra_principals
from spa.settings import ProvisionSettings

APP = "0a000000-0000-4000-8000-00000000000a"
CHECKPOINT = "0b000000-0000-4000-8000-00000000000b"


class Recorder:
    def __init__(self) -> None:
        self.statements: list[str] = []

    async def exec_driver_sql(self, statement: str, *_: Any) -> None:
        self.statements.append(statement)


async def test_each_login_role_is_labelled_with_its_object_id() -> None:
    recorder = Recorder()
    await label_entra_principals(recorder, {"spa_app": APP, "spa_checkpoint": CHECKPOINT})  # type: ignore[arg-type]
    assert recorder.statements == [
        f"SECURITY LABEL FOR \"pgaadauth\" ON ROLE spa_app IS 'aadauth,oid={APP},type=service'",
        'SECURITY LABEL FOR "pgaadauth" ON ROLE spa_checkpoint IS '
        f"'aadauth,oid={CHECKPOINT},type=service'",
    ]


@pytest.mark.parametrize(
    ("principals", "message"),
    [
        ({"spa_agent_ro": APP}, "not a login role"),
        ({"postgres": APP}, "not a login role"),
        # The scanner stays without any credential for the whole of CP1.
        ({"spa_scanner": APP}, "spa_scanner is fenced"),
        ({"spa_app": APP.upper()}, "object id"),
        ({"spa_app": "x' OR '1"}, "object id"),
    ],
)
async def test_anything_else_is_refused_before_a_statement_runs(
    principals: dict[str, str], message: str
) -> None:
    recorder = Recorder()
    with pytest.raises(ProvisionError, match=message):
        await label_entra_principals(recorder, principals)  # type: ignore[arg-type]
    assert recorder.statements == []


def test_settings_parse_role_object_pairs(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_PROVISION_DATABASE_URL", "postgresql+asyncpg://admin@db/spa")
    monkeypatch.setenv(
        "SPA_PROVISION_ENTRA_PRINCIPALS", f"spa_app={APP}, spa_checkpoint={CHECKPOINT}"
    )
    assert ProvisionSettings().entra_principal_ids() == {
        "spa_app": APP,
        "spa_checkpoint": CHECKPOINT,
    }


def test_a_role_gets_a_password_or_an_entra_mapping_never_both(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPA_PROVISION_DATABASE_URL", "postgresql+asyncpg://admin@db/spa")
    monkeypatch.setenv("SPA_PROVISION_ENTRA_PRINCIPALS", f"spa_app={APP}")
    monkeypatch.setenv("SPA_PROVISION_APP_PASSWORD", "s3cret")
    with pytest.raises(ValidationError, match="spa_app"):
        ProvisionSettings()
