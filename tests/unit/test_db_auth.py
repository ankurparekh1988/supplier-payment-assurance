import asyncio
import json
import logging
import ssl
from types import TracebackType
from typing import Any

import pytest
from azure.core.credentials import AccessToken
from pydantic import ValidationError

from spa.adapters import azure_identity
from spa.db.auth import (
    DATABASE_SCOPE,
    REFRESH_MARGIN_SECONDS,
    DatabaseAuth,
    DatabaseAuthMode,
    TokenPassword,
    database_target,
    github_oidc_assertion,
)
from spa.settings import MigratorSettings, Settings

CLIENT = "0a000000-0000-4000-8000-00000000000b"
TENANT = "00000000-0000-4000-8000-000000000002"
URL = "postgresql+asyncpg://spa_app@db.example/spa"


class FakeCredential:
    """Hands out numbered tokens that expire ``lifetime`` seconds after issue."""

    def __init__(self, clock: list[float], lifetime: float = 3600.0) -> None:
        self.clock = clock
        self.lifetime = lifetime
        self.scopes: list[tuple[str, ...]] = []
        self.closed = False

    async def get_token(self, *scopes: str, **_: Any) -> AccessToken:
        self.scopes.append(scopes)
        return AccessToken(f"token-{len(self.scopes)}", int(self.clock[0] + self.lifetime))

    async def close(self) -> None:
        self.closed = True

    async def __aenter__(self) -> "FakeCredential":
        return self

    async def __aexit__(
        self,
        exc_type: type[BaseException] | None = None,
        exc_value: BaseException | None = None,
        traceback: TracebackType | None = None,
    ) -> None:
        await self.close()


async def test_a_token_is_reused_until_five_minutes_before_it_expires() -> None:
    clock = [1_000.0]
    credential = FakeCredential(clock)
    password = TokenPassword(credential, clock=lambda: clock[0])

    assert await password() == "token-1"
    clock[0] += 3600 - REFRESH_MARGIN_SECONDS - 1
    assert await password() == "token-1"
    clock[0] += 1
    assert await password() == "token-2"
    assert credential.scopes == [(DATABASE_SCOPE,), (DATABASE_SCOPE,)]


async def test_concurrent_connects_share_one_token_request() -> None:
    clock = [0.0]
    credential = FakeCredential(clock)
    password = TokenPassword(credential, clock=lambda: clock[0])

    tokens = await asyncio.gather(*(password() for _ in range(5)))

    assert set(tokens) == {"token-1"}
    assert len(credential.scopes) == 1


async def test_password_mode_puts_the_password_on_the_url_and_adds_nothing() -> None:
    async with database_target(URL, DatabaseAuth(DatabaseAuthMode.PASSWORD, "s3cret")) as target:
        assert target.url.password == "s3cret"
        assert target.connect_args == {}


async def test_entra_mode_supplies_a_per_connect_token_over_verified_tls() -> None:
    clock = [0.0]
    credential = FakeCredential(clock)
    entra = DatabaseAuth(DatabaseAuthMode.ENTRA_MI, client_id=CLIENT)

    async with database_target(URL, entra, credential=credential) as target:
        assert target.url.password is None
        password = target.connect_args["password"]
        assert isinstance(password, TokenPassword)
        assert await password() == "token-1"
        tls = target.connect_args["ssl"]
        assert isinstance(tls, ssl.SSLContext)
        assert tls.verify_mode is ssl.CERT_REQUIRED
        assert tls.check_hostname is True
    # A credential the caller passed in is the caller's to close.
    assert credential.closed is False


@pytest.mark.parametrize(
    "url",
    [
        # Query parameters the driver reads would move the connection elsewhere.
        "postgresql+asyncpg://spa_app@db.example/spa?host=10.0.0.5",
        "postgresql+asyncpg://spa_app@db.example/spa?sslmode=disable",
        "postgresql+asyncpg://spa_app@db.example/spa?database=10.0.0.5",
        "postgresql+psycopg://spa_app@db.example/spa",
        "postgresql+asyncpg://spa_app@/spa",  # no host: a socket or an environment default
    ],
)
async def test_entra_mode_refuses_a_url_that_could_redirect_the_connection(url: str) -> None:
    entra = DatabaseAuth(DatabaseAuthMode.ENTRA_MI, client_id=CLIENT)
    with pytest.raises(ValueError) as caught:
        async with database_target(url, entra, credential=FakeCredential([0.0])):
            pass
    assert "10.0.0.5" not in str(caught.value)


async def test_password_mode_keeps_its_local_url_as_given() -> None:
    local = "postgresql+asyncpg://spa_app@127.0.0.1:5432/spa?host=127.0.0.1"
    async with database_target(local, DatabaseAuth(DatabaseAuthMode.PASSWORD, "pw")) as target:
        assert dict(target.url.query) == {"host": "127.0.0.1"}


async def test_entra_mode_refuses_a_url_that_carries_a_password() -> None:
    entra = DatabaseAuth(DatabaseAuthMode.ENTRA_MI, client_id=CLIENT)
    with pytest.raises(ValueError, match="must not carry a password") as caught:
        async with database_target(
            "postgresql+asyncpg://spa_app:s3cret@db.example/spa",
            entra,
            credential=FakeCredential([0.0]),
        ):
            pass
    assert "s3cret" not in str(caught.value)


async def test_the_managed_identity_credential_names_the_client_and_nothing_else(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[dict[str, Any]] = []

    def managed(**kwargs: Any) -> FakeCredential:
        made.append(kwargs)
        return FakeCredential([0.0])

    monkeypatch.setattr(azure_identity, "ManagedIdentityCredential", managed)
    async with database_target(URL, DatabaseAuth(DatabaseAuthMode.ENTRA_MI, client_id=CLIENT)):
        pass
    assert made == [{"client_id": CLIENT}]


async def test_the_oidc_credential_names_tenant_and_client_and_uses_the_github_assertion(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    made: list[dict[str, Any]] = []

    def assertion(**kwargs: Any) -> FakeCredential:
        made.append(kwargs)
        return FakeCredential([0.0])

    monkeypatch.setattr(azure_identity, "ClientAssertionCredential", assertion)
    oidc = DatabaseAuth(DatabaseAuthMode.ENTRA_OIDC, client_id=CLIENT, tenant_id=TENANT)
    async with database_target(URL, oidc):
        pass
    assert made == [{"tenant_id": TENANT, "client_id": CLIENT, "func": github_oidc_assertion}]


async def test_a_credential_this_module_made_is_closed_on_exit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    credential = FakeCredential([0.0])
    monkeypatch.setattr(azure_identity, "ManagedIdentityCredential", lambda **_: credential)
    async with database_target(URL, DatabaseAuth(DatabaseAuthMode.ENTRA_MI, client_id=CLIENT)):
        pass
    assert credential.closed is True


def test_the_github_assertion_asks_for_the_exchange_audience_without_redirects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class Response:
        def __enter__(self) -> "Response":
            return self

        def __exit__(self, *_: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps({"value": "the-assertion"}).encode()

    class Opener:
        def open(self, request: Any, timeout: float) -> Response:
            seen["url"] = request.full_url
            seen["authorization"] = request.get_header("Authorization")
            seen["timeout"] = timeout
            return Response()

    monkeypatch.setenv(
        "ACTIONS_ID_TOKEN_REQUEST_URL", "https://token.actions.example/x?api-version=2.0"
    )
    monkeypatch.setenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", "request-token")
    monkeypatch.setattr(azure_identity, "_no_redirect_opener", Opener)

    assert github_oidc_assertion() == "the-assertion"
    assert seen["url"] == (
        "https://token.actions.example/x?api-version=2.0&audience=api%3A%2F%2FAzureADTokenExchange"
    )
    assert seen["authorization"] == "Bearer request-token"
    assert seen["timeout"] == 10


def test_the_github_assertion_refuses_outside_a_workflow(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_URL", raising=False)
    monkeypatch.delenv("ACTIONS_ID_TOKEN_REQUEST_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="GitHub OIDC"):
        github_oidc_assertion()


async def test_no_token_reaches_the_logs(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)
    clock = [0.0]
    password = TokenPassword(FakeCredential(clock), clock=lambda: clock[0])
    await password()
    assert "token-1" not in caplog.text
    assert "token-1" not in repr(password)


# Settings: every process names its mode explicitly; nothing falls back.


def _env(monkeypatch: pytest.MonkeyPatch, prefix: str, **values: str) -> None:
    monkeypatch.setenv(f"{prefix}DATABASE_URL", URL)
    for key, value in values.items():
        monkeypatch.setenv(f"{prefix}{key}", value)


def test_password_is_the_default_mode(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, "SPA_", DATABASE_PASSWORD="s3cret")
    assert Settings().auth() == DatabaseAuth(DatabaseAuthMode.PASSWORD, "s3cret")


def test_managed_identity_needs_a_canonical_client_id(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, "SPA_", DATABASE_AUTH="entra-mi")
    with pytest.raises(ValidationError, match="SPA_AZURE_CLIENT_ID"):
        Settings()
    monkeypatch.setenv("SPA_AZURE_CLIENT_ID", CLIENT.upper())
    with pytest.raises(ValidationError, match="SPA_AZURE_CLIENT_ID"):
        Settings()
    monkeypatch.setenv("SPA_AZURE_CLIENT_ID", CLIENT)
    assert Settings().auth() == DatabaseAuth(DatabaseAuthMode.ENTRA_MI, client_id=CLIENT)


def test_oidc_needs_the_tenant_too(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, "SPA_MIGRATOR_", DATABASE_AUTH="entra-oidc", AZURE_CLIENT_ID=CLIENT)
    with pytest.raises(ValidationError, match="SPA_MIGRATOR_AZURE_TENANT_ID"):
        MigratorSettings()
    monkeypatch.setenv("SPA_MIGRATOR_AZURE_TENANT_ID", TENANT)
    assert MigratorSettings().auth() == DatabaseAuth(
        DatabaseAuthMode.ENTRA_OIDC, client_id=CLIENT, tenant_id=TENANT
    )


def test_entra_modes_refuse_a_password(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(
        monkeypatch, "SPA_", DATABASE_AUTH="entra-mi", AZURE_CLIENT_ID=CLIENT, DATABASE_PASSWORD="x"
    )
    with pytest.raises(ValidationError, match="no password"):
        Settings()


def test_password_mode_refuses_azure_identity_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    # A half-switched deployment must fail, not quietly keep using a password.
    _env(monkeypatch, "SPA_", AZURE_CLIENT_ID=CLIENT)
    with pytest.raises(ValidationError, match="SPA_DATABASE_AUTH"):
        Settings()


def test_an_unknown_mode_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    _env(monkeypatch, "SPA_", DATABASE_AUTH="default")
    with pytest.raises(ValidationError):
        Settings()
