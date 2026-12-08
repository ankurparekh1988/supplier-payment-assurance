"""How a process authenticates to PostgreSQL: a password locally, Entra in Azure.

Every process names its mode explicitly; there is no default credential chain and no
fallback from one mode to another.

- ``password``: local development and tests. The password goes on the URL object.
- ``entra-mi``: a user-assigned managed identity, named by its client id.
- ``entra-oidc``: a GitHub Actions OIDC token exchanged for the identity's Entra token,
  with the tenant and client named explicitly.

In the Entra modes asyncpg receives an async callable as its password. asyncpg awaits it
for every new physical connection, so a token is only ever presented at connect time; an
open connection outlives its token, as PostgreSQL checks it only at login. The callable
reuses a token until five minutes before it expires. TLS verifies the server certificate
and host name against the system trust store.
"""

import ssl
from collections.abc import AsyncIterator, Mapping
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from sqlalchemy import URL, make_url
from sqlalchemy.exc import ArgumentError

from spa.adapters import azure_identity
from spa.adapters.azure_identity import (
    DATABASE_SCOPE,
    REFRESH_MARGIN_SECONDS,
    AsyncTokenCredential,
    TokenPassword,
    github_oidc_assertion,
)

__all__ = [
    "DATABASE_SCOPE",
    "REFRESH_MARGIN_SECONDS",
    "DatabaseAuth",
    "DatabaseAuthMode",
    "DatabaseTarget",
    "TokenPassword",
    "database_target",
    "database_url_with_password",
    "entra_credential",
    "github_oidc_assertion",
    "password_target",
]


class DatabaseAuthMode(StrEnum):
    """How a process proves its database identity."""

    PASSWORD = "password"  # noqa: S105 - a mode name, not a secret
    ENTRA_MI = "entra-mi"
    ENTRA_OIDC = "entra-oidc"


@dataclass(frozen=True, slots=True)
class DatabaseAuth:
    """One process's database authentication, as configured.

    Attributes:
        mode (DatabaseAuthMode): The mode.
        password (str | None): The password, in password mode only.
        client_id (str | None): The Entra application (client) id, in the Entra modes.
        tenant_id (str | None): The directory id, in ``entra-oidc`` mode.
    """

    mode: DatabaseAuthMode
    password: str | None = field(default=None, repr=False)
    client_id: str | None = None
    tenant_id: str | None = None


@dataclass(frozen=True, slots=True)
class DatabaseTarget:
    """What an engine needs to connect: the URL and the driver's extra arguments.

    Attributes:
        url (URL): The URL; it carries a password only in password mode.
        connect_args (Mapping[str, Any]): Passed to asyncpg (token callable and TLS).
    """

    url: URL
    connect_args: Mapping[str, Any] = field(default_factory=dict, repr=False)


def database_url_with_password(database_url: str, password: str | None) -> URL:
    """Return the database URL with a separately supplied password applied.

    Building a ``URL`` object (not string concatenation) means a password with ``@``,
    ``/`` or ``:`` needs no escaping.

    Args:
        database_url (str): Async PostgreSQL URL, with or without a password.
        password (str | None): Password to use, or None to keep the URL's own.

    Returns:
        URL: The URL to connect with.

    Raises:
        ValueError: If the URL can't be parsed. The message never includes the URL.
    """
    try:
        url = make_url(database_url)
    except (ArgumentError, ValueError):
        # The parser's message can echo the URL, password included.
        raise ValueError("database_url is malformed") from None
    return url if password is None else url.set(password=password)


def tls_context() -> ssl.SSLContext:
    """Verify the server's certificate chain and host name against the system CAs.

    Returns:
        ssl.SSLContext: The context.
    """
    return ssl.create_default_context()


def entra_credential(
    mode: DatabaseAuthMode, client_id: str | None, tenant_id: str | None
) -> AsyncTokenCredential:
    """The one credential an Entra mode names; never a chain, never a fallback.

    Args:
        mode (DatabaseAuthMode): ``entra-mi`` or ``entra-oidc``.
        client_id (str | None): The identity's client id.
        tenant_id (str | None): The directory id (``entra-oidc``).

    Returns:
        AsyncTokenCredential: The credential; the caller closes it.

    Raises:
        ValueError: For password mode.
    """
    if mode is DatabaseAuthMode.ENTRA_MI:
        return azure_identity.managed_identity(client_id)
    if mode is DatabaseAuthMode.ENTRA_OIDC:
        return azure_identity.workflow_identity(tenant_id, client_id)
    raise ValueError("password mode has no Entra credential")


def _credential(auth: DatabaseAuth) -> AsyncTokenCredential:
    return entra_credential(auth.mode, auth.client_id, auth.tenant_id)


@asynccontextmanager
async def database_target(
    database_url: str | URL,
    auth: DatabaseAuth,
    *,
    credential: AsyncTokenCredential | None = None,
) -> AsyncIterator[DatabaseTarget]:
    """Provide the connection target for one identity, for the caller's lifetime.

    Args:
        database_url (str | URL): Async PostgreSQL URL for the identity.
        auth (DatabaseAuth): How it authenticates.
        credential (AsyncTokenCredential | None): A credential to use instead of the
            mode's own (tests). One passed in is left open; one made here is closed.

    Yields:
        DatabaseTarget: The URL and driver arguments.

    Raises:
        ValueError: In an Entra mode, if the URL carries a password, isn't the asyncpg
            driver, names no host, or has query parameters (the driver reads them, so
            they could move the connection or turn TLS off). The message never includes
            the URL.
    """
    url = database_url_with_password(
        database_url.render_as_string(hide_password=False)
        if isinstance(database_url, URL)
        else database_url,
        None,
    )
    if auth.mode is DatabaseAuthMode.PASSWORD:
        yield DatabaseTarget(url.set(password=auth.password) if auth.password else url)
        return
    if url.password is not None:
        raise ValueError("an Entra database URL must not carry a password")
    if url.drivername != "postgresql+asyncpg" or not url.host or url.query:
        raise ValueError("an Entra database URL names its host, asyncpg and nothing else")
    owned = credential is None
    active = _credential(auth) if credential is None else credential
    try:
        yield DatabaseTarget(url, {"password": TokenPassword(active), "ssl": tls_context()})
    finally:
        if owned:
            await active.close()


def password_target(database_url: str, password: str | None) -> DatabaseTarget:
    """The target for password mode, built without an event loop.

    Args:
        database_url (str): Async PostgreSQL URL.
        password (str | None): Password supplied separately, or None to keep the URL's.

    Returns:
        DatabaseTarget: The URL with the password applied, and no extra arguments.
    """
    return DatabaseTarget(database_url_with_password(database_url, password))
