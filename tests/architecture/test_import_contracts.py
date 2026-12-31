"""Import-linter contracts: loaded, kept on real code, and able to fail."""

import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
EXPECTED_CONTRACTS = 10
LINT_IMPORTS = shutil.which("lint-imports")


def _run(config: Path, cwd: Path) -> subprocess.CompletedProcess[str]:
    assert LINT_IMPORTS, "lint-imports must be installed (uv sync)"
    return subprocess.run(  # noqa: S603 - fixed executable, no shell
        [LINT_IMPORTS, "--config", str(config), "--no-cache"],
        cwd=cwd,
        capture_output=True,
        # The report is read as UTF-8 and the child writes it so, whatever the code page.
        encoding="utf-8",
        check=False,
        env={**os.environ, "PYTHONPATH": str(cwd / "src"), "PYTHONIOENCODING": "utf-8"},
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
        # ADR 0017: the agent reads only through its ports.
        ({"spa/agent/x.py": "import spa.db.y\n", "spa/db/y.py": ""}, "The agent package never"),
        ({"spa/agent/x.py": "import sqlalchemy\n"}, "The agent package never"),
        # ADR 0019: the use cases reach the runner only through their own port.
        (
            {"spa/app/x.py": "import spa.agent.runner\n", "spa/agent/runner.py": ""},
            "The application layer never imports the agent",
        ),
        ({"spa/domain/x.py": "import spa.agent.pack\n"}, "Domain is pure"),
        # Screening makes no model calls: its modules never import a model client.
        ({"spa/db/screening.py": "import spa.app.ai\n"}, "Screening code never imports"),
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


def _planted(tmp_path: Path, files: dict[str, str]) -> subprocess.CompletedProcess[str]:
    shutil.copytree(
        REPO / "src" / "spa", tmp_path / "src" / "spa", ignore=shutil.ignore_patterns("__pycache__")
    )
    for rel, body in files.items():
        target = tmp_path / "src" / rel
        with target.open("a", encoding="utf-8") as handle:
            handle.write(body)
    return _run(REPO / ".importlinter", tmp_path)


@pytest.mark.parametrize("importer", ["spa/db/agent_session.py", "spa/worker/consume.py"])
def test_only_jobs_import_agent_qualify(tmp_path: Path, importer: str) -> None:
    # Any other importer, even inside spa.db, breaks the contract; spa.jobs keeps it.
    broken = _planted(tmp_path / "broken", {importer: "\nimport spa.db.agent_qualify\n"})
    assert re.search(r"Only the jobs entry point imports.*BROKEN", broken.stdout), broken.stdout
    kept = _planted(tmp_path / "kept", {"spa/jobs.py": "\nimport spa.db.agent_qualify\n"})
    assert kept.returncode == 0, kept.stdout


def test_only_the_binding_code_imports_the_scope_seal(tmp_path: Path) -> None:
    # The guard, or any other module, can't build a scope by hand.
    broken = _planted(tmp_path / "broken", {"spa/agent/guard.py": "\nimport spa.agent.seal\n"})
    assert re.search(r"Only the binding code builds.*BROKEN", broken.stdout), broken.stdout


def test_the_helper_reads_lint_imports_output_as_utf8(monkeypatch: pytest.MonkeyPatch) -> None:
    # Under some Windows launchers the console code page can't decode the report.
    seen: dict[str, object] = {}

    def fake_run(*args: object, **kwargs: object) -> subprocess.CompletedProcess[str]:
        seen.update(kwargs)
        return subprocess.CompletedProcess([], 0, "", "")

    monkeypatch.setattr(subprocess, "run", fake_run)
    _run(REPO / ".importlinter", REPO)
    env = seen["env"]
    assert isinstance(env, dict)
    assert (seen["encoding"], env["PYTHONIOENCODING"]) == ("utf-8", "utf-8")


def test_the_rules_only_contracts_forbid_every_model_path() -> None:
    # One pasted block can split another's list; the count alone would still pass.
    import configparser

    config = configparser.ConfigParser()
    config.read(REPO / ".importlinter", encoding="utf-8")
    model_paths = {
        "spa.agent", "spa.adapters.metered", "spa.app.ai", "spa.app.ai_cache",
        "spa.app.ai_text", "spa.app.investigations", "spa.main",
    }  # fmt: skip
    for name in ("screening-no-ai", "anomaly-no-ai"):
        forbidden = set(config[f"importlinter:contract:{name}"]["forbidden_modules"].split())
        assert forbidden == model_paths, name
