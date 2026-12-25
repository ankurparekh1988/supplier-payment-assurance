"""The image's web build gets every local file its Vite config imports.

The Dockerfile copies the web files one by one and .dockerignore denies everything else, so
a new import of the config would leave the image build unable to resolve it.
"""

import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def _local_imports() -> list[str]:
    config = (ROOT / "web" / "vite.config.ts").read_text(encoding="utf-8")
    return [f"web/{m.removeprefix('./')}" for m in re.findall(r"from '(\./[^']+)'", config)]


def test_every_local_import_of_the_vite_config_reaches_the_web_build() -> None:
    dockerfile = (ROOT / "Dockerfile").read_text(encoding="utf-8")
    allowed = (ROOT / ".dockerignore").read_text(encoding="utf-8").splitlines()
    copied = " ".join(line for line in dockerfile.splitlines() if line.startswith("COPY web/"))
    imports = _local_imports()
    assert imports, "the config imports nothing local: update this test"
    for path in imports:
        assert path in copied.split(), f"{path} isn't copied into the web build"
        assert f"!{path}" in allowed, f"{path} is excluded by .dockerignore"
