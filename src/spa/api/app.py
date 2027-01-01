"""FastAPI application factory with liveness and readiness endpoints."""

import secrets
from collections.abc import AsyncIterator, Callable, Mapping
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from starlette.responses import Response
from starlette.types import Scope

from spa import __version__
from spa.api.anomalies import anomalies_router
from spa.api.auth import auth_router, install_problem_handler
from spa.api.cases import cases_router
from spa.api.investigations import investigations_router
from spa.api.outbox import outbox_router
from spa.api.screening import screening_router
from spa.app.anomaly_cases import AnomalyCaseService
from spa.app.cases import CaseService
from spa.app.identity import IdentityService
from spa.app.investigations import InvestigationService
from spa.app.ops import RecoveryService
from spa.app.readiness import ReadinessProbe, ReadinessProbeProvider, is_ready
from spa.app.screening_cases import ScreeningCaseService

IdentityProvider = Callable[[], AbstractAsyncContextManager[IdentityService]]
"""Opens the identity service (its key fetcher and database engine) for the app's life."""
RecoveryProvider = Callable[[IdentityService], AbstractAsyncContextManager[RecoveryService]]
InvestigationProvider = Callable[
    [IdentityService], AbstractAsyncContextManager[InvestigationService]
]
"""Opens outbox recovery (and its queue client) on top of the identity service."""
CaseProvider = Callable[[IdentityService], CaseService]
"""Builds the case use cases on top of the identity service."""
AnomalyProvider = Callable[[IdentityService], AnomalyCaseService]
"""Builds the anomaly case use cases on top of the identity service."""


STATIC_HEADERS: Mapping[str, str] = {
    # The UI keeps its sign-in tokens in session storage, so script injection is the risk
    # that matters: only same-origin code, no frames (pop-up sign-in only), and requests
    # only to this API and Microsoft's sign-in endpoints.
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self' https://login.microsoftonline.com; frame-src 'none'; "
        "frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "Referrer-Policy": "no-referrer",
    "X-Content-Type-Options": "nosniff",
}
"""Headers on every static UI response; API responses never get them."""


NONCE_PLACEHOLDER = "SPA-CSP-NONCE"
"""Where the build puts each page load's style nonce (Vite ``html.cspNonce``)."""

_PAGES = frozenset({".", "", "index.html"})


def page_policy(nonce: str) -> str:
    """Return the UI policy that also lets this page load's nonced styles run.

    Args:
        nonce (str): The page load's nonce.

    Returns:
        str: ``STATIC_HEADERS``' policy with the nonce added to ``style-src`` only.
    """
    policy = STATIC_HEADERS["Content-Security-Policy"]
    return policy.replace("style-src 'self'", f"style-src 'self' 'nonce-{nonce}'", 1)


class _StaticWithHeaders(StaticFiles):
    """The built UI, served with ``STATIC_HEADERS``; the page gets a fresh style nonce."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """Serve one static file with the UI's security headers.

        Args:
            path (str): The file path under the mount.
            scope (Scope): The ASGI scope.

        Returns:
            Response: The file response, or StaticFiles' 404.
        """
        if path in _PAGES and self.directory is not None:
            # Material UI injects its styles at runtime. A nonce per load lets exactly
            # those run; never cached or revalidated, so a nonce is never reused.
            nonce = secrets.token_urlsafe(18)
            html = (Path(self.directory) / "index.html").read_text(encoding="utf-8")
            page = Response(html.replace(NONCE_PLACEHOLDER, nonce), media_type="text/html")
            page.headers.update(STATIC_HEADERS)
            page.headers["Content-Security-Policy"] = page_policy(nonce)
            page.headers["Cache-Control"] = "no-store"
            return page
        response = await super().get_response(path, scope)
        response.headers.update(STATIC_HEADERS)
        return response


class HealthStatus(BaseModel):
    """Liveness response."""

    status: Literal["ok"]


class ReadyStatus(BaseModel):
    """Readiness response. The body never names the failing dependency."""

    status: Literal["ready", "unavailable"]


def create_app(
    probe_provider: ReadinessProbeProvider,
    *,
    readiness_timeout_seconds: float,
    web_dist_dir: Path | None = None,
    identity_provider: IdentityProvider | None = None,
    recovery_provider: RecoveryProvider | None = None,
    case_provider: CaseProvider | None = None,
    investigation_provider: InvestigationProvider | None = None,
    anomaly_provider: AnomalyProvider | None = None,
) -> FastAPI:
    """Build the API application.

    Args:
        probe_provider (ReadinessProbeProvider): Opens the readiness probe at startup
            and closes it at shutdown.
        readiness_timeout_seconds (float): Overall budget for one readiness check.
        web_dist_dir (Path | None): Built web UI to serve at ``/``. Ignored when None or
            when the directory has no ``index.html``.
        identity_provider (IdentityProvider | None): Opens the identity service. When
            None, sign-in isn't configured and every protected route returns 503.
        recovery_provider (RecoveryProvider | None): Opens outbox recovery; needs the
            identity service. When None, recovery routes return 503.
        case_provider (CaseProvider | None): Builds the case use cases; needs the
            identity service. When None, case routes return 503.
        investigation_provider (InvestigationProvider | None): Opens the investigation
            use cases; needs the identity service. When None, their routes return 503.
        anomaly_provider (AnomalyProvider | None): Builds the anomaly case use cases;
            needs the identity service. When None, their routes return 503.

    Returns:
        FastAPI: The configured application.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # The probe's engine opens no connection here, so the API starts even while the
        # database is down; /ready reports it instead.
        async with AsyncExitStack() as stack:
            app.state.readiness_probe = await stack.enter_async_context(probe_provider())
            app.state.identity = (
                await stack.enter_async_context(identity_provider())
                if identity_provider is not None
                else None
            )
            app.state.recovery = (
                await stack.enter_async_context(recovery_provider(app.state.identity))
                if recovery_provider is not None and app.state.identity is not None
                else None
            )
            app.state.cases = (
                case_provider(app.state.identity)
                if case_provider is not None and app.state.identity is not None
                else None
            )
            app.state.anomalies = (
                anomaly_provider(app.state.identity)
                if anomaly_provider is not None and app.state.identity is not None
                else None
            )
            # Screening review needs only the identity service.
            app.state.screening = (
                ScreeningCaseService(app.state.identity) if app.state.identity is not None else None
            )
            app.state.investigations = (
                await stack.enter_async_context(investigation_provider(app.state.identity))
                if investigation_provider is not None and app.state.identity is not None
                else None
            )
            yield

    app = FastAPI(
        title="Supplier Payment Assurance",
        version=__version__,
        lifespan=lifespan,
    )

    @app.get(
        "/health",
        tags=["operations"],
        description="Liveness: the process is running. Never touches a dependency.",
    )
    async def health() -> HealthStatus:
        """Report that the process is alive without touching any dependency.

        Returns:
            HealthStatus: Always ``{"status": "ok"}`` while the process runs.
        """
        return HealthStatus(status="ok")

    @app.get(
        "/ready",
        tags=["operations"],
        description="Readiness: the database answers within the readiness budget.",
        responses={
            200: {"model": ReadyStatus, "description": "The database answered in time."},
            503: {"model": ReadyStatus, "description": "A dependency is unavailable."},
        },
    )
    async def ready(request: Request) -> JSONResponse:
        """Report whether the database answers within the readiness budget.

        Args:
            request (Request): The incoming request; its app holds the readiness probe.

        Returns:
            JSONResponse: 200 ``{"status": "ready"}``, or 503
            ``{"status": "unavailable"}`` with no detail about the failure.
        """
        probe: ReadinessProbe = request.app.state.readiness_probe
        if await is_ready(probe, readiness_timeout_seconds):
            return JSONResponse(ReadyStatus(status="ready").model_dump())
        return JSONResponse(ReadyStatus(status="unavailable").model_dump(), status_code=503)

    install_problem_handler(app)
    app.include_router(auth_router())
    app.include_router(outbox_router())
    # Before the case routes, whose "/{case_id}/{kind}" would otherwise take these paths.
    app.include_router(investigations_router())
    app.include_router(screening_router())
    app.include_router(anomalies_router())  # before the case id routes
    app.include_router(cases_router())

    if web_dist_dir is not None and (web_dist_dir / "index.html").is_file():
        # Mounted last so API routes win. StaticFiles has no SPA fallback, so an unknown
        # path stays a 404 instead of becoming index.html with status 200.
        app.mount("/", _StaticWithHeaders(directory=web_dist_dir, html=True), name="web")

    return app
