"""Composition root: the only module that wires adapters into the API.

Run with ``uvicorn --factory spa.main:build_app``.
"""

from contextlib import AbstractAsyncContextManager

from fastapi import FastAPI

from spa.api.app import create_app
from spa.app.readiness import ReadinessProbe
from spa.db.readiness import postgres_readiness_probe
from spa.settings import Settings


def build_app(settings: Settings | None = None) -> FastAPI:
    """Create the application from validated settings.

    Args:
        settings (Settings | None): Settings to use. Loaded from the environment when
            None, which fails fast on missing or malformed values.

    Returns:
        FastAPI: The wired application.
    """
    resolved = settings if settings is not None else Settings()
    database_url = resolved.database_url.get_secret_value()
    password = resolved.database_password.get_secret_value() if resolved.database_password else None

    def probe_provider() -> AbstractAsyncContextManager[ReadinessProbe]:
        return postgres_readiness_probe(database_url, password)

    return create_app(
        probe_provider,
        readiness_timeout_seconds=resolved.readiness_timeout_seconds,
        web_dist_dir=resolved.web_dist_dir,
    )
