"""Queues by account URL and the process's managed identity, as an alternative to the
local connection string. The real allow and deny per identity are proven in Azure."""

import base64
from typing import Any

import pytest
from pydantic import ValidationError

from spa.adapters import storage_queue
from spa.adapters.storage_queue import queue_opener
from spa.settings import JobSettings, Settings

CLIENT = "0a000000-0000-4000-8000-00000000000b"
URL = "https://spadata.queue.core.windows.net"
KEY = base64.b64encode(b"e" * 32).decode()  # deliberately low-entropy test value


def _job_env(monkeypatch: pytest.MonkeyPatch, **values: str) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", "postgresql+asyncpg://spa_worker@db.example/spa")
    monkeypatch.setenv("SPA_WINDOW_STATE", "database")
    monkeypatch.setenv("SPA_ENVELOPE_KEY", KEY)
    for key, value in values.items():
        monkeypatch.setenv(f"SPA_{key}", value)


def test_a_job_uses_its_managed_identity_for_the_queue(monkeypatch: pytest.MonkeyPatch) -> None:
    _job_env(monkeypatch, DATABASE_AUTH="entra-mi", AZURE_CLIENT_ID=CLIENT, QUEUE_ACCOUNT_URL=URL)
    settings = JobSettings()
    assert settings.queue_account_url == URL and settings.queue_connection is None


def test_a_job_needs_exactly_one_queue_target(monkeypatch: pytest.MonkeyPatch) -> None:
    _job_env(monkeypatch, DATABASE_AUTH="entra-mi", AZURE_CLIENT_ID=CLIENT)
    with pytest.raises(ValidationError, match="exactly one"):
        JobSettings()
    monkeypatch.setenv("SPA_QUEUE_ACCOUNT_URL", URL)
    monkeypatch.setenv("SPA_QUEUE_CONNECTION", "UseDevelopmentStorage=true")
    with pytest.raises(ValidationError, match="exactly one"):
        JobSettings()


def test_the_account_url_needs_the_managed_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    _job_env(monkeypatch, QUEUE_ACCOUNT_URL=URL, DATABASE_PASSWORD="x")
    with pytest.raises(ValidationError, match="entra-mi"):
        JobSettings()


@pytest.mark.parametrize(
    "url", ["http://spadata.queue.core.windows.net", "https://evil.example", f"{URL}/spa-work"]
)
def test_only_a_queue_account_endpoint_is_accepted(
    monkeypatch: pytest.MonkeyPatch, url: str
) -> None:
    _job_env(monkeypatch, DATABASE_AUTH="entra-mi", AZURE_CLIENT_ID=CLIENT, QUEUE_ACCOUNT_URL=url)
    with pytest.raises(ValidationError, match=r"queue\.core\.windows\.net"):
        JobSettings()


def test_the_api_fast_path_accepts_the_account_url(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SPA_DATABASE_URL", "postgresql+asyncpg://spa_app@db.example/spa")
    monkeypatch.setenv("SPA_DATABASE_AUTH", "entra-mi")
    monkeypatch.setenv("SPA_AZURE_CLIENT_ID", CLIENT)
    monkeypatch.setenv("SPA_QUEUE_ACCOUNT_URL", URL)
    with pytest.raises(ValidationError, match="SPA_ENVELOPE_KEY"):
        Settings()
    monkeypatch.setenv("SPA_ENVELOPE_KEY", KEY)
    assert Settings().queue_configured


async def test_the_opener_builds_clients_on_the_account_url_with_the_named_identity(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[dict[str, Any]] = []

    class Credential:
        closed = False

        async def close(self) -> None:
            Credential.closed = True

        async def get_token(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("no token is needed to build a client")

    def managed(**kwargs: Any) -> Credential:
        made.append(kwargs)
        return Credential()

    monkeypatch.setattr(storage_queue, "ManagedIdentityCredential", managed)
    async with queue_opener(None, URL, CLIENT) as open_named:
        queue = open_named("spa-work")
        assert queue.url == f"{URL}/spa-work"
        await queue.close()
    assert made == [{"client_id": CLIENT}]
    assert Credential.closed


async def test_the_opener_uses_the_connection_string_locally() -> None:
    async with queue_opener("UseDevelopmentStorage=true", None, None) as open_named:
        queue = open_named("spa-work")
        assert queue.url.startswith("http://127.0.0.1:10001/")
        await queue.close()
