import pytest
from pydantic import ValidationError

from spa.settings import MigratorSettings, ProvisionSettings, Settings

VALID = "postgresql+asyncpg://spa:local-only@localhost:5432/spa"


def test_missing_database_url_fails_fast(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("SPA_DATABASE_URL", raising=False)
    with pytest.raises(ValidationError):
        Settings()


def test_non_async_driver_is_rejected_without_echoing_the_url(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", "postgresql://spa:hunter2@localhost/spa")
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    assert "hunter2" not in str(excinfo.value)


def test_url_is_secret_and_timeout_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", VALID)
    settings = Settings()
    assert "local-only" not in repr(settings)
    assert settings.readiness_timeout_seconds == 2.0
    monkeypatch.setenv("SPA_READINESS_TIMEOUT_SECONDS", "0")
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    "url",
    [
        "postgresql+asyncpg://spa:hunter2@localhost:notaport/spa",  # non-numeric port
        "postgresql+asyncpg://spa:hunter2@localhost:99999/spa",  # out-of-range port
        "postgresql+asyncpg://spa:hunter2@/spa",  # no host
        "postgresql+asyncpg://spa:hunter2@localhost:5432/",  # no database
    ],
)
def test_malformed_url_with_the_right_scheme_fails_without_echoing_it(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", url)
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    assert "hunter2" not in str(excinfo.value)
    assert "notaport" not in str(excinfo.value)


def test_readiness_budget_is_capped_at_two_seconds(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", VALID)
    monkeypatch.setenv("SPA_READINESS_TIMEOUT_SECONDS", "2.5")
    with pytest.raises(ValidationError):
        Settings()


def test_each_identity_reads_only_its_own_variables(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", VALID)
    monkeypatch.setenv("SPA_MIGRATOR_DATABASE_URL", "postgresql+asyncpg://spa_migrator@db/spa")
    monkeypatch.setenv("SPA_MIGRATOR_DATABASE_PASSWORD", "migrator-secret")
    migrator = MigratorSettings()
    assert migrator.password() == "migrator-secret"
    assert "migrator-secret" not in repr(migrator)
    # The runtime identity never picks up the migrator's password.
    assert Settings().password() is None


def test_migrator_url_is_validated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_MIGRATOR_DATABASE_URL", "postgresql://spa:hunter2@db/spa")
    with pytest.raises(ValidationError) as excinfo:
        MigratorSettings()
    assert "hunter2" not in str(excinfo.value)


def test_provision_passwords_are_optional_and_keyed_by_role(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPA_PROVISION_DATABASE_URL", "postgresql+asyncpg://spa@db/spa")
    monkeypatch.setenv("SPA_PROVISION_APP_PASSWORD", "app-secret")
    monkeypatch.setenv("SPA_PROVISION_MIGRATOR_PASSWORD", "m-secret")
    settings = ProvisionSettings()
    assert settings.role_passwords() == {"spa_migrator": "m-secret", "spa_app": "app-secret"}
    assert "app-secret" not in repr(settings)
