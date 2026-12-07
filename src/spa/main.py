"""Composition root: the only module that wires adapters into the API.

Run with ``uvicorn --factory spa.main:build_app``.
"""

import logging
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager

import httpx
from fastapi import FastAPI

from spa.adapters.entra import FETCH_BUDGET_SECONDS, EntraConfig, EntraVerifier, https_fetch
from spa.adapters.storage_queue import open_queue
from spa.api.app import CaseProvider, IdentityProvider, RecoveryProvider, create_app
from spa.app.cases import CaseService
from spa.app.dispatch import FastPath
from spa.app.identity import IdentityService, Pseudonyms
from spa.app.lifecycle import Gate, RunMode, window_provider
from spa.app.ops import RecoveryService
from spa.app.readiness import ReadinessProbe
from spa.db.auth_store import PostgresAuthStore
from spa.db.engine import runtime_engine
from spa.db.readiness import postgres_readiness_probe
from spa.settings import Settings


def identity_provider(settings: Settings) -> IdentityProvider | None:
    """Build the identity service's lifecycle, or None when sign-in isn't configured.

    Args:
        settings (Settings): Validated settings.

    Returns:
        IdentityProvider | None: Opens the key fetcher and database engine together.
    """
    if not settings.auth_configured:
        return None
    config = EntraConfig(
        api_client_id=settings.entra_api_client_id or "",
        spa_client_id=settings.entra_spa_client_id or "",
        tenants=settings.allowed_tenants(),
    )
    pseudonyms = Pseudonyms(settings.pseudonym_key_bytes())
    database_url = settings.database_url.get_secret_value()
    password = settings.password()

    @asynccontextmanager
    async def provide() -> AsyncIterator[IdentityService]:
        engine = runtime_engine(database_url, password)
        # No redirects: keys come only from the fixed authority URL.
        client = httpx.AsyncClient(timeout=FETCH_BUDGET_SECONDS, follow_redirects=False)
        try:
            verifier = EntraVerifier(config, https_fetch(client))
            yield IdentityService(verifier, PostgresAuthStore(engine), pseudonyms)
        finally:
            await client.aclose()
            await engine.dispose()

    return provide


def recovery_provider(settings: Settings) -> RecoveryProvider:
    """Build outbox recovery, with the post-commit fast path when a queue is configured.

    Args:
        settings (Settings): Validated settings.

    Returns:
        RecoveryProvider: Opens the queue client, if any, for the app's life.
    """
    gate = Gate(window_provider(settings.window_state), RunMode.NORMAL)
    key = settings.envelope_key_bytes()
    connection = settings.queue_connection

    @asynccontextmanager
    async def provide(identity: IdentityService) -> AsyncIterator[RecoveryService]:
        if key is None or connection is None:
            # No queue: replayed work waits for the dispatcher's sweep.
            yield RecoveryService(identity, gate)
            return
        async with open_queue(connection.get_secret_value(), settings.queue_work) as work:
            yield RecoveryService(identity, gate, FastPath(work, key))

    return provide


def case_provider(settings: Settings) -> CaseProvider:
    """Build the case use cases (reads and decisions).

    Args:
        settings (Settings): Validated settings.

    Returns:
        CaseProvider: Builds the case service on the identity service.
    """
    gate = Gate(window_provider(settings.window_state), RunMode.NORMAL)
    return lambda identity: CaseService(identity, gate)


def log_to_stderr() -> None:
    """Send the application's INFO lines to stderr (API and jobs alike)."""
    # Uvicorn configures only its own loggers; without this, the application's INFO
    # lines (refusal reasons) would be dropped.
    app_logger = logging.getLogger("spa")
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(levelname)s:     %(name)s: %(message)s"))
        app_logger.addHandler(handler)
        app_logger.setLevel(logging.INFO)


def build_app(settings: Settings | None = None) -> FastAPI:
    """Create the application from validated settings.

    Args:
        settings (Settings | None): Settings to use. Loaded from the environment when
            None, which fails fast on missing or malformed values.

    Returns:
        FastAPI: The wired application.
    """
    log_to_stderr()
    resolved = settings if settings is not None else Settings()
    database_url = resolved.database_url.get_secret_value()
    password = resolved.password()

    def probe_provider() -> AbstractAsyncContextManager[ReadinessProbe]:
        return postgres_readiness_probe(database_url, password)

    return create_app(
        probe_provider,
        readiness_timeout_seconds=resolved.readiness_timeout_seconds,
        web_dist_dir=resolved.web_dist_dir,
        identity_provider=identity_provider(resolved),
        recovery_provider=recovery_provider(resolved),
        case_provider=case_provider(resolved),
    )
