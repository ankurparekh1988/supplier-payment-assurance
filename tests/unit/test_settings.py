import pytest
from pydantic import ValidationError

from spa.settings import Settings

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
