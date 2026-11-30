"""FastAPI application factory with liveness and readiness endpoints."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from spa import __version__
from spa.app.readiness import ReadinessProbe, ReadinessProbeProvider, is_ready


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
) -> FastAPI:
    """Build the API application.

    Args:
        probe_provider (ReadinessProbeProvider): Opens the readiness probe at startup
            and closes it at shutdown.
        readiness_timeout_seconds (float): Overall budget for one readiness check.
        web_dist_dir (Path | None): Built web UI to serve at ``/``. Ignored when None or
            when the directory has no ``index.html``.

    Returns:
        FastAPI: The configured application.
    """

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # The probe's engine opens no connection here, so the API starts even while the
        # database is down; /ready reports it instead.
        async with probe_provider() as probe:
            app.state.readiness_probe = probe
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

    if web_dist_dir is not None and (web_dist_dir / "index.html").is_file():
        # Mounted last so API routes win. StaticFiles has no SPA fallback, so an unknown
        # path stays a 404 instead of becoming index.html with status 200.
        app.mount("/", StaticFiles(directory=web_dist_dir, html=True), name="web")

    return app
