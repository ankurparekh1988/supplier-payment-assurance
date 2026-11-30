"""The committed OpenAPI document is the API contract; drift must be a reviewed change.

Regenerate deliberately with ``uv run python scripts/update_openapi_snapshot.py`` and
review the diff. This test never rewrites the expected file.
"""

import json
from pathlib import Path

from scripts.update_openapi_snapshot import SNAPSHOT, canonical_openapi


def test_openapi_matches_committed_snapshot() -> None:
    expected = Path(SNAPSHOT).read_text(encoding="utf-8")
    assert canonical_openapi() == expected, (
        "OpenAPI changed. Run scripts/update_openapi_snapshot.py and review the diff."
    )


def test_ready_documents_both_outcomes() -> None:
    paths = json.loads(canonical_openapi())["paths"]
    ready = paths["/ready"]["get"]["responses"]
    for status in ("200", "503"):
        schema = ready[status]["content"]["application/json"]["schema"]
        assert schema == {"$ref": "#/components/schemas/ReadyStatus"}, status
    assert set(paths["/health"]["get"]["responses"]) >= {"200"}
