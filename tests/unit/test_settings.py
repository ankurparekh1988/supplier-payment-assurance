import base64

import pytest
from pydantic import ValidationError

from spa.settings import JobSettings, MigratorSettings, ProvisionSettings, Settings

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


def test_the_session_idle_limit_defaults_to_15_minutes_and_is_bounded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", VALID)
    assert Settings().session_idle_minutes == 15
    monkeypatch.setenv("SPA_SESSION_IDLE_MINUTES", "5")
    assert Settings().session_idle_minutes == 5
    for bad in ("0", "61"):
        monkeypatch.setenv("SPA_SESSION_IDLE_MINUTES", bad)
        with pytest.raises(ValidationError):
            Settings()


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


_KEY = base64.b64encode(b"k" * 33).decode()  # deliberately low-entropy test value
_AUTH = {
    "SPA_ENTRA_API_CLIENT_ID": "a0000000-0000-4000-8000-0000000000a1",
    "SPA_ENTRA_SPA_CLIENT_ID": "a0000000-0000-4000-8000-0000000000b2",
    "SPA_ENTRA_ALLOWED_TENANTS": "10000000-0000-4000-8000-000000000001",
    "SPA_PSEUDONYM_KEY": _KEY,
}


def _env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", VALID)
    for name in (*_AUTH, "SPA_ENTRA_ACCESS_AUTH_TIME"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_sign_in_is_off_when_nothing_is_configured(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch)
    assert not Settings().auth_configured
    # Compose passes unset variables as empty strings.
    _env(monkeypatch, **dict.fromkeys(_AUTH, ""))
    assert not Settings().auth_configured


def test_sign_in_settings_parse(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, **_AUTH)
    settings = Settings()
    assert settings.auth_configured
    assert len(settings.allowed_tenants()) == 1
    assert len(settings.pseudonym_key_bytes()) >= 32
    assert _KEY not in repr(settings)


@pytest.mark.parametrize("missing", list(_AUTH))
def test_sign_in_settings_are_all_or_nothing(monkeypatch: pytest.MonkeyPatch, missing: str) -> None:
    _env(monkeypatch, **{k: v for k, v in _AUTH.items() if k != missing})
    with pytest.raises(ValidationError):
        Settings()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SPA_ENTRA_API_CLIENT_ID", "not-a-uuid"),
        ("SPA_ENTRA_SPA_CLIENT_ID", "A0000000-0000-4000-8000-0000000000B2"),
        ("SPA_ENTRA_ALLOWED_TENANTS", " , "),
        ("SPA_ENTRA_ALLOWED_TENANTS", "10000000-0000-4000-8000-000000000001,common"),
        ("SPA_PSEUDONYM_KEY", "c2hvcnQ="),
        ("SPA_PSEUDONYM_KEY", "not base64 at all!"),
        ("SPA_ENTRA_ACCESS_AUTH_TIME", "true"),
        ("SPA_ENTRA_SPA_CLIENT_ID", "a0000000-0000-4000-8000-0000000000a1"),  # same as the API
    ],
)
def test_sign_in_settings_reject_bad_values_without_echoing_the_key(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    _env(monkeypatch, **{**_AUTH, name: value})
    with pytest.raises(ValidationError) as excinfo:
        Settings()
    assert _KEY not in str(excinfo.value)


# --- Queue and job settings (SPA-05) ---

ENVELOPE_KEY = base64.b64encode(b"e" * 32).decode()  # deliberately low-entropy test value
JOB_ENV = {
    "SPA_DATABASE_URL": VALID,
    "SPA_QUEUE_CONNECTION": "UseDevelopmentStorage=true",
    "SPA_ENVELOPE_KEY": ENVELOPE_KEY,
    "SPA_WINDOW_STATE": "local-open",
}


def _job_env(monkeypatch: pytest.MonkeyPatch, values: dict[str, str]) -> None:
    for name in (*JOB_ENV, "SPA_QUEUE_WORK", "SPA_QUEUE_POISON"):
        monkeypatch.delenv(name, raising=False)
    for name, value in values.items():
        monkeypatch.setenv(name, value)


def test_jobs_need_every_setting_and_hide_secrets(monkeypatch: pytest.MonkeyPatch) -> None:
    _job_env(monkeypatch, JOB_ENV)
    settings = JobSettings()
    assert settings.envelope_key_bytes() == b"e" * 32
    assert (settings.queue_work, settings.queue_poison) == ("spa-work", "spa-poison")
    assert ENVELOPE_KEY not in repr(settings) and "UseDevelopment" not in repr(settings)
    for missing in ("SPA_QUEUE_CONNECTION", "SPA_ENVELOPE_KEY", "SPA_WINDOW_STATE"):
        _job_env(monkeypatch, {k: v for k, v in JOB_ENV.items() if k != missing})
        with pytest.raises(ValidationError):
            JobSettings()


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("SPA_ENVELOPE_KEY", base64.b64encode(b"short").decode()),
        ("SPA_ENVELOPE_KEY", "not base64!"),
        ("SPA_WINDOW_STATE", "open"),
        ("SPA_QUEUE_WORK", "Bad_Name"),
        ("SPA_QUEUE_WORK", "a--b"),
        ("SPA_QUEUE_POISON", "spa-work"),
    ],
)
def test_job_settings_reject_bad_values_without_echoing_them(
    monkeypatch: pytest.MonkeyPatch, name: str, value: str
) -> None:
    _job_env(monkeypatch, {**JOB_ENV, name: value})
    with pytest.raises(ValidationError) as caught:
        JobSettings()
    if name == "SPA_ENVELOPE_KEY":
        assert value not in str(caught.value)


def test_the_api_fast_path_is_all_or_nothing(monkeypatch: pytest.MonkeyPatch) -> None:
    _job_env(monkeypatch, {"SPA_DATABASE_URL": VALID})
    assert Settings().envelope_key_bytes() is None
    _job_env(monkeypatch, {"SPA_DATABASE_URL": VALID, "SPA_ENVELOPE_KEY": ENVELOPE_KEY})
    with pytest.raises(ValidationError):
        Settings()
    _job_env(
        monkeypatch,
        {
            "SPA_DATABASE_URL": VALID,
            "SPA_ENVELOPE_KEY": ENVELOPE_KEY,
            "SPA_QUEUE_CONNECTION": "UseDevelopmentStorage=true",
        },
    )
    assert Settings().envelope_key_bytes() == b"e" * 32
