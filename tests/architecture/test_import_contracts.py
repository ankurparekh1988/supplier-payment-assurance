"""Import-linter contracts: loaded, kept on real code, and able to fail."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EXPECTED_CONTRACTS = 4
LINT_IMPORTS = shutil.which("lint-imports")


def _run(config: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    assert LINT_IMPORTS, "lint-imports must be installed (uv sync)"
    return subprocess.run(  # noqa: S603 - fixed executable, no shell
        [LINT_IMPORTS, "--config", str(config), "--no-cache"],
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        env={**os.environ, "PYTHONPATH": str(cwd / "src")},
    )


def test_all_contracts_load_and_pass_on_real_code() -> None:
    result = _run(REPO / ".importlinter", REPO)
    summary = re.search(r"Contracts: (\d+) kept, (\d+) broken", result.stdout)
    assert summary, result.stdout + result.stderr
    assert (int(summary[1]), int(summary[2])) == (EXPECTED_CONTRACTS, 0)
    assert result.returncode == 0


@pytest.mark.parametrize(
    ("files", "broken_contract"),
    [
        # Direct: domain imports infrastructure.
        ({"spa/domain/x.py": "import spa.db.y\n", "spa/db/y.py": ""}, "Domain is pure"),
        # Indirect: domain -> app -> adapters is caught via app's own contract and domain's.
        (
            {
                "spa/domain/x.py": "import spa.app.u\n",
                "spa/app/u.py": "import spa.adapters.z\n",
                "spa/adapters/z.py": "",
            },
            "Domain is pure",
        ),
        # External: an entry point importing an I/O client directly.
        ({"spa/api/x.py": "import httpx\n"}, "Only adapters import external I/O clients"),
        # Token handling stays in the Entra adapter.
        ({"spa/app/x.py": "import jwt\n"}, "Only adapters import external I/O clients"),
        # Rule 5: transport reaching the database.
        ({"spa/api/x.py": "import spa.db.y\n", "spa/db/y.py": ""}, "Entry points call application"),
        # Rule 2: application layer reaching infrastructure or a database driver.
        ({"spa/app/x.py": "import spa.db.y\n", "spa/db/y.py": ""}, "Application layer never"),
        ({"spa/app/x.py": "import sqlalchemy\n"}, "Application layer never"),
        # Rule 5: transport bypassing use cases with its own database engine.
        ({"spa/api/x.py": "import sqlalchemy\n"}, "Entry points call application"),
    ],
)
def test_contract_fails_on_planted_violation(
    tmp_path: Path, files: dict[str, str], broken_contract: str
) -> None:
    # Copy the real package markers so empty packages are discovered, then plant one violation.
    shutil.copytree(
        REPO / "src" / "spa", tmp_path / "src" / "spa", ignore=shutil.ignore_patterns("__pycache__")
    )
    for rel, body in files.items():
        target = tmp_path / "src" / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(body, encoding="utf-8")
    result = _run(REPO / ".importlinter", tmp_path)
    assert result.returncode != 0
    assert re.search(rf"{re.escape(broken_contract)}.*BROKEN", result.stdout)
