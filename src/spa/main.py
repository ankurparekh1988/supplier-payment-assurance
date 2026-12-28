"""Composition root: the only module that wires adapters into the API.

Run with ``uvicorn --factory spa.main:build_app``.
"""

import logging
from collections.abc import AsyncIterator, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from datetime import timedelta

import httpx
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine

from spa.adapters.azure_identity import (
    AsyncTokenCredential,
    cli_identity,
    managed_identity,
    signed_in_object_id,
    workflow_identity,
)
from spa.adapters.entra import FETCH_BUDGET_SECONDS, EntraConfig, EntraVerifier, https_fetch
from spa.adapters.ledger_snapshots import BlobSnapshotStore
from spa.adapters.ledger_table import TableLedgerStore
from spa.adapters.metered import AzureAiConfig, NoLedger, azure_ports
from spa.adapters.storage_queue import queue_opener
from spa.api.app import (
    CaseProvider,
    IdentityProvider,
    InvestigationProvider,
    RecoveryProvider,
    create_app,
)
from spa.app.ai import AiPorts
from spa.app.ai_cache import CachedPii, CachedShield
from spa.app.cases import CaseService
from spa.app.dispatch import FastPath
from spa.app.identity import IdentityService, Pseudonyms, SignInNonces
from spa.app.investigations import InvestigationService
from spa.app.ledger_store import LedgerStore, SnapshotStore
from spa.app.lifecycle import Gate, RunMode, window_provider
from spa.app.ops import RecoveryService
from spa.app.readiness import ReadinessProbe
from spa.app.spend import Ledger, LedgerGate
from spa.app.spend_owner import maintain
from spa.db.auth import DatabaseAuthMode
from spa.db.auth_store import PostgresAuthStore
from spa.db.engine import identity_engine
from spa.db.investigations import investigation_handlers
from spa.db.readiness import postgres_readiness_probe
from spa.db.window_state import Admission, DatabaseWindow
from spa.settings import AiSettings, LedgerSettings, Settings
from spa.testing.ai_fake import fake_ports


class EngineSlot:
    """The API's engine, once the identity service has opened it; the gate reads through it."""

    engine: AsyncEngine | None = None


def _gate(settings: Settings, slot: EngineSlot) -> Gate:
    if settings.window_state == "database":
        # Until the engine is open the state reads as unavailable, so the gate refuses.
        return Gate(DatabaseWindow(lambda: slot.engine), RunMode.NORMAL)
    return Gate(window_provider(settings.window_state), RunMode.NORMAL)


def identity_provider(
    settings: Settings, slot: EngineSlot | None = None
) -> IdentityProvider | None:
    """Build the identity service's lifecycle, or None when sign-in isn't configured.

    Args:
        settings (Settings): Validated settings.
        slot (EngineSlot | None): Receives the engine while it is open.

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
    nonces = SignInNonces(settings.pseudonym_key_bytes())
    database_url = settings.database_url.get_secret_value()
    auth = settings.auth()
    admission = Admission.NORMAL if settings.window_state == "database" else None
    idle = timedelta(minutes=settings.session_idle_minutes)

    @asynccontextmanager
    async def provide() -> AsyncIterator[IdentityService]:
        async with identity_engine(database_url, auth, admission=admission) as engine:
            if slot is not None:
                slot.engine = engine
            # No redirects: keys come only from the fixed authority URL.
            client = httpx.AsyncClient(timeout=FETCH_BUDGET_SECONDS, follow_redirects=False)
            try:
                verifier = EntraVerifier(config, https_fetch(client))
                yield IdentityService(
                    verifier, PostgresAuthStore(engine), pseudonyms, idle=idle, nonces=nonces
                )
            finally:
                await client.aclose()
                if slot is not None:
                    slot.engine = None

    return provide


def recovery_provider(settings: Settings, slot: EngineSlot | None = None) -> RecoveryProvider:
    """Build outbox recovery, with the post-commit fast path when a queue is configured.

    Args:
        settings (Settings): Validated settings.
        slot (EngineSlot | None): Where the gate finds the engine (database window state).

    Returns:
        RecoveryProvider: Opens the queue client, if any, for the app's life.
    """
    gate = _gate(settings, slot or EngineSlot())
    key = settings.envelope_key_bytes()
    connection = settings.queue_connection.get_secret_value() if settings.queue_connection else None

    # An admin failure that makes a task DEAD runs its handler's terminal callback.
    handlers = investigation_handlers()

    @asynccontextmanager
    async def provide(identity: IdentityService) -> AsyncIterator[RecoveryService]:
        if key is None or not settings.queue_configured:
            # No queue: replayed work waits for the dispatcher's sweep.
            yield RecoveryService(identity, gate, handlers=handlers)
            return
        async with (
            queue_opener(connection, settings.queue_account_url, settings.azure_client_id) as queue,
            queue(settings.queue_work) as work,
        ):
            yield RecoveryService(identity, gate, FastPath(work, key), handlers)

    return provide


def investigation_provider(
    settings: Settings, slot: EngineSlot | None = None
) -> InvestigationProvider:
    """Build investigation requests and reads, with the fast path when a queue is set.

    Args:
        settings (Settings): Validated settings.
        slot (EngineSlot | None): Where the gate finds the engine (database window state).

    Returns:
        InvestigationProvider: Opens the queue client, if any, for the app's life.
    """
    gate = _gate(settings, slot or EngineSlot())
    key = settings.envelope_key_bytes()
    connection = settings.queue_connection.get_secret_value() if settings.queue_connection else None

    @asynccontextmanager
    async def provide(identity: IdentityService) -> AsyncIterator[InvestigationService]:
        if key is None or not settings.queue_configured:
            yield InvestigationService(identity, gate)  # the sweep publishes
            return
        async with (
            queue_opener(connection, settings.queue_account_url, settings.azure_client_id) as queue,
            queue(settings.queue_work) as work,
        ):
            yield InvestigationService(identity, gate, FastPath(work, key).publish)

    return provide


def case_provider(settings: Settings, slot: EngineSlot | None = None) -> CaseProvider:
    """Build the case use cases (reads and decisions).

    Args:
        settings (Settings): Validated settings.
        slot (EngineSlot | None): Where the gate finds the engine (database window state).

    Returns:
        CaseProvider: Builds the case service on the identity service.
    """
    gate = _gate(settings, slot or EngineSlot())
    return lambda identity: CaseService(identity, gate)


STORAGE_SCOPE = "https://storage.azure.com/.default"


@asynccontextmanager
async def ledger_stores(
    settings: LedgerSettings,
) -> AsyncIterator[tuple[LedgerStore, SnapshotStore, str]]:
    """Open the ledger table and snapshot container, keyless, for this process.

    Args:
        settings (LedgerSettings): Configured ledger settings.

    Yields:
        tuple[LedgerStore, SnapshotStore, str]: The stores and the caller's object id.
    """
    if settings.auth == "entra-cli":
        identity = cli_identity()
    elif settings.auth == "entra-oidc":
        identity = workflow_identity(settings.azure_tenant_id, settings.azure_client_id)
    else:
        identity = managed_identity(settings.azure_client_id)
    try:
        caller = await signed_in_object_id(identity, STORAGE_SCOPE)
        async with (
            TableLedgerStore.from_endpoint(
                settings.table_endpoint or "", settings.table_name, identity
            ) as table,
            BlobSnapshotStore.from_url(settings.snapshot_container_url or "", identity) as snaps,
        ):
            yield table, snaps, caller
    finally:
        await identity.close()


def ai_provider(
    settings: AiSettings,
    *,
    credential: AsyncTokenCredential | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    ledger: Callable[[], AbstractAsyncContextManager[tuple[LedgerStore, SnapshotStore, str]]]
    | None = None,
) -> Callable[[], AbstractAsyncContextManager[AiPorts]]:
    """Build the AI ports for this process, behind the contract 13 caches.

    Fake mode wires the deterministic fakes. Azure mode wires the real adapters with the
    durable ledger's gate when the ledger is configured, after the session-start check
    and reconciliation; otherwise :class:`NoLedger`, so every call is refused before a
    token is requested.

    Args:
        settings (AiSettings): Validated AI settings.
        credential (AsyncTokenCredential | None): Tests only; otherwise the configured
            identity.
        transport (httpx.AsyncBaseTransport | None): Tests only.
        ledger (Callable | None): Opens the ledger stores (see :func:`ledger_stores`);
            None keeps :class:`NoLedger`.

    Returns:
        Callable[[], AbstractAsyncContextManager[AiPorts]]: Opens the ports for the
            process's life.
    """

    def cached(ports: AiPorts) -> AiPorts:
        return AiPorts(CachedShield(ports.shield), CachedPii(ports.pii), ports.embedder, ports.chat)

    @asynccontextmanager
    async def provide() -> AsyncIterator[AiPorts]:
        if settings.mode == "fake":
            yield cached(fake_ports())
            return
        config = AzureAiConfig(
            openai_endpoint=settings.openai_endpoint or "",
            safety_endpoint=settings.safety_endpoint or "",
            language_endpoint=settings.language_endpoint or "",
            chat_deployment=settings.chat_deployment or "",
            embedding_deployment=settings.embedding_deployment or "",
            openai_scope=settings.openai_scope,
            cognitive_scope=settings.cognitive_scope,
        )
        if credential is not None:
            identity = credential
        elif settings.auth is DatabaseAuthMode.ENTRA_OIDC:
            identity = workflow_identity(settings.azure_tenant_id, settings.azure_client_id)
        else:
            identity = managed_identity(settings.azure_client_id)
        if ledger is None:
            async with azure_ports(config, NoLedger(), identity, transport=transport) as ports:
                yield cached(ports)
            return
        async with ledger() as (store, snapshots, caller):
            spend = Ledger(store, snapshots, caller=caller)
            await maintain(spend)
            gate = LedgerGate(spend)
            async with azure_ports(config, gate, identity, transport=transport) as ports:
                yield cached(ports)

    return provide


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
    auth = resolved.auth()
    slot = EngineSlot()

    def probe_provider() -> AbstractAsyncContextManager[ReadinessProbe]:
        return postgres_readiness_probe(database_url, auth)

    return create_app(
        probe_provider,
        readiness_timeout_seconds=resolved.readiness_timeout_seconds,
        web_dist_dir=resolved.web_dist_dir,
        identity_provider=identity_provider(resolved, slot),
        recovery_provider=recovery_provider(resolved, slot),
        case_provider=case_provider(resolved, slot),
        investigation_provider=investigation_provider(resolved, slot),
    )
