"""Entra credentials for the database, storage and the workflow: one per identity.

Each mode names exactly one credential: a user-assigned managed identity by its client
id, or a GitHub Actions OIDC token exchanged for an identity with the tenant and client
named. There is no default credential chain and no fallback. :class:`TokenPassword`
turns a credential into the password asyncpg asks for at every new connection.
"""

import asyncio
import json
import os
import time
import urllib.parse
import urllib.request
from collections.abc import Callable
from typing import Any

from azure.core.credentials_async import AsyncTokenCredential
from azure.identity.aio import ClientAssertionCredential, ManagedIdentityCredential

__all__ = [
    "DATABASE_SCOPE",
    "REFRESH_MARGIN_SECONDS",
    "AsyncTokenCredential",
    "TokenPassword",
    "github_oidc_assertion",
    "managed_identity",
    "workflow_identity",
]

DATABASE_SCOPE = "https://ossrdbms-aad.database.windows.net/.default"
"""The Entra scope Azure Database for PostgreSQL accepts."""
REFRESH_MARGIN_SECONDS = 300
OIDC_AUDIENCE = "api://AzureADTokenExchange"
OIDC_TIMEOUT_SECONDS = 10


class TokenPassword:
    """An asyncpg password callable that returns a current Entra token."""

    def __init__(
        self, credential: AsyncTokenCredential, *, clock: Callable[[], float] = time.time
    ) -> None:
        """Keep the credential; nothing is requested until the first connect.

        Args:
            credential (AsyncTokenCredential): Issues the identity's tokens.
            clock (Callable[[], float]): Seconds since the epoch; tests inject one.
        """
        self._credential = credential
        self._clock = clock
        self._token: str | None = None
        self._expires_on = 0.0
        self._lock = asyncio.Lock()

    def __repr__(self) -> str:
        """Never show the token.

        Returns:
            str: A redacted form.
        """
        return "TokenPassword(<redacted>)"

    async def __call__(self) -> str:
        """Return a token valid for at least five more minutes.

        Returns:
            str: The access token.
        """
        # One request at a time: a burst of new connections shares one refresh.
        async with self._lock:
            if self._token is None or self._clock() >= self._expires_on - REFRESH_MARGIN_SECONDS:
                issued = await self._credential.get_token(DATABASE_SCOPE)
                self._token, self._expires_on = issued.token, float(issued.expires_on)
            return self._token


def _no_redirect_opener() -> urllib.request.OpenerDirector:
    class _Refuse(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *_: Any, **__: Any) -> None:
            return None  # the token request is never sent anywhere else

    return urllib.request.build_opener(_Refuse)


def github_oidc_assertion() -> str:
    """Fetch this workflow run's OIDC token for the Entra token exchange.

    Returns:
        str: The signed assertion.

    Raises:
        RuntimeError: Outside a workflow with ``id-token: write``, or on any failure.
            The message never includes a token.
    """
    url = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_URL")
    bearer = os.environ.get("ACTIONS_ID_TOKEN_REQUEST_TOKEN")
    if not url or not bearer:
        raise RuntimeError("GitHub OIDC isn't available to this process")
    audience = urllib.parse.urlencode({"audience": OIDC_AUDIENCE})
    request = urllib.request.Request(  # noqa: S310 - the runner's own https endpoint
        f"{url}&{audience}", headers={"Authorization": f"Bearer {bearer}"}
    )
    try:
        with _no_redirect_opener().open(request, timeout=OIDC_TIMEOUT_SECONDS) as response:
            value = json.loads(response.read())["value"]
    except Exception:
        raise RuntimeError("GitHub OIDC token request failed") from None
    if not isinstance(value, str) or not value:
        raise RuntimeError("GitHub OIDC token request failed")
    return value


def managed_identity(client_id: str | None) -> AsyncTokenCredential:
    """The user-assigned managed identity with this client id.

    Args:
        client_id (str | None): Its client id.

    Returns:
        AsyncTokenCredential: The credential; the caller closes it.
    """
    return ManagedIdentityCredential(client_id=client_id)


def workflow_identity(tenant_id: str | None, client_id: str | None) -> AsyncTokenCredential:
    """The identity this workflow run's GitHub OIDC token is exchanged for.

    Args:
        tenant_id (str | None): The directory id.
        client_id (str | None): The identity's client id.

    Returns:
        AsyncTokenCredential: The credential; the caller closes it.
    """
    return ClientAssertionCredential(
        tenant_id=tenant_id or "", client_id=client_id or "", func=github_oidc_assertion
    )
