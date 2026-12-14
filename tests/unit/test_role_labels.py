"""The UI names every FR-24 role the server knows, and no others."""

import re
from pathlib import Path

from spa.app.authz import Role

FORMAT_TS = Path(__file__).resolve().parents[2] / "web" / "src" / "format.ts"


def _ui_role_keys() -> set[str]:
    """Return the keys of the ``role`` label map in the web app's format module."""
    source = FORMAT_TS.read_text(encoding="utf-8")
    block = re.search(r"^\s*role: \{(?P<body>.*?)^\s*\},", source, re.S | re.M)
    assert block is not None, "format.ts has no role label map"
    return set(re.findall(r"^\s*(\w+):", block["body"], re.M))


def test_ui_role_labels_match_the_server_roles() -> None:
    assert _ui_role_keys() == {role.value for role in Role}
