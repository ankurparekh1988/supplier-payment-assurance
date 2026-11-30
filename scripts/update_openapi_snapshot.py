"""Write the canonical OpenAPI document to ``tests/snapshots/openapi.json``."""

import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

from spa.api.app import create_app
from spa.app.readiness import ReadinessProbe

SNAPSHOT = Path(__file__).resolve().parents[1] / "tests" / "snapshots" / "openapi.json"


class _NoProbe:
    async def check(self) -> None:
        """Never called: building the schema doesn't run the lifespan."""


@asynccontextmanager
async def _provider() -> AsyncIterator[ReadinessProbe]:
    yield _NoProbe()


def canonical_openapi() -> str:
    """Return the OpenAPI document as stable, sorted JSON.

    Returns:
        str: The document with sorted keys, 2-space indent and a trailing newline.
    """
    app = create_app(_provider, readiness_timeout_seconds=2.0)
    return json.dumps(app.openapi(), indent=2, sort_keys=True) + "\n"


if __name__ == "__main__":
    SNAPSHOT.write_text(canonical_openapi(), encoding="utf-8", newline="\n")
    print(f"wrote {SNAPSHOT}")
