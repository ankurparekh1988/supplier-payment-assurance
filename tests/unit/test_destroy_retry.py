"""A failed destroy is retried only when every error is the provider's false delete failure."""

import json
import subprocess
import sys
from pathlib import Path

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "window" / "destroy_retry.py"
FALSE_FAILURE = (
    'deleting Job (Resource Group Name: "rg"\nJob Name: "caj-spa-worker"): polling after Delete: '
    'internal-error: polling support for the Content-Type "" was not implemented: <nil>'
)


def _error(summary: str, address: str) -> dict[str, object]:
    return {
        "@level": "error",
        "type": "diagnostic",
        "diagnostic": {"severity": "error", "summary": summary, "detail": "", "address": address},
    }


def _run(tmp_path: Path, lines: list[object]) -> subprocess.CompletedProcess[str]:
    log = tmp_path / "apply.jsonl"
    log.write_text("\n".join(x if isinstance(x, str) else json.dumps(x) for x in lines) + "\n")
    return subprocess.run(  # noqa: S603
        [sys.executable, str(SCRIPT), str(log)], capture_output=True, text=True, check=False
    )


def test_only_the_providers_false_delete_failures_may_retry(tmp_path: Path) -> None:
    lines: list[object] = [
        "Initializing the backend...",  # not JSON: ignored
        {"@level": "info", "type": "apply_complete", "@message": "x: Destruction complete"},
        _error(FALSE_FAILURE, 'module.platform.azurerm_container_app_job.this["worker"]'),
        _error(FALSE_FAILURE.replace("Job", "App"), "module.platform.azurerm_container_app.api[0]"),
    ]
    result = _run(tmp_path, lines)
    assert result.returncode == 0
    assert 'azurerm_container_app_job.this["worker"]' in result.stdout


def test_any_other_error_stops_the_destroy(tmp_path: Path) -> None:
    lines: list[object] = [
        _error(FALSE_FAILURE, 'module.platform.azurerm_container_app_job.this["worker"]'),
        _error("deleting Administrator: AadAuthPrincipalDropFailed", "module.platform.x.admin"),
    ]
    assert _run(tmp_path, lines).returncode == 1


def test_a_failure_with_no_error_reported_stops_the_destroy(tmp_path: Path) -> None:
    assert _run(tmp_path, ["Error: something outside Terraform's JSON"]).returncode == 1
