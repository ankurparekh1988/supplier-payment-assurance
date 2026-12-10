"""azurerm's false Container Apps delete failure: whether an apply may take one more pass.

Usage:
    python scripts/window/false_delete.py classify destroy|replace <apply.jsonl> <plan.json>
    python scripts/window/false_delete.py confine <plan2.json> <addresses file>

azurerm reports some Container Apps deletes as failed while polling, though Azure completes
them; the resources stay in state, and Terraform skips what depends on them.

``classify``: passes only when the apply reported at least one error and every error is that
failure, on a resource the reviewed plan deletes (``destroy``: an app or job) or replaces
(``replace``: a job only, to switch its trigger). Prints the failed addresses.

``confine``: the recovery plan only creates those addresses; anything else is refused.

Exit 0 when the check holds, 1 when it doesn't, 2 on bad arguments.
"""

import json
import sys
from pathlib import Path
from typing import Any

POLLING = 'polling support for the Content-Type "" was not implemented'
# What each mode may retry: resource type -> the summary's start.
DELETES = {
    "destroy": {
        "azurerm_container_app_job": "deleting Job (",
        "azurerm_container_app": "deleting Container App (",
    },
    "replace": {"azurerm_container_app_job": "deleting Job ("},
}
PLANNED = {"destroy": [["delete"]], "replace": [["delete", "create"], ["create", "delete"]]}
IGNORED = (["no-op"], ["read"])


def _type(address: str) -> str:
    # module.platform.azurerm_container_app_job.this["worker"] -> azurerm_container_app_job
    parts = [p for p in address.split(".") if p.startswith("azurerm_")]
    return parts[0] if parts else ""


def _errors(log: Path) -> list[dict[str, Any]]:
    errors = []
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # init output and other plain lines
        if isinstance(entry, dict) and entry.get("@level") == "error":
            errors.append(entry.get("diagnostic") or {})
    return errors


def _changes(plan: Path) -> dict[str, list[str]]:
    data = json.loads(plan.read_text(encoding="utf-8"))
    return {c["address"]: c["change"]["actions"] for c in data.get("resource_changes", [])}


def classify(mode: str, log: Path, plan: Path) -> tuple[list[str], list[str]]:
    """The failed addresses when only the false delete failure occurred.

    Args:
        mode (str): ``destroy`` or ``replace``.
        log (Path): The apply's ``terraform apply -json`` lines.
        plan (Path): ``terraform show -json`` of the saved plan that was applied.

    Returns:
        tuple[list[str], list[str]]: The failed addresses, and the problems (empty when it holds).
    """
    errors, planned = _errors(log), _changes(plan)
    if not errors:
        return [], ["the apply failed without reporting an error"]
    addresses, problems = [], []
    for error in errors:
        address, summary = str(error.get("address", "")), str(error.get("summary", ""))
        start = DELETES[mode].get(_type(address))
        if start is None or not summary.startswith(start) or POLLING not in summary:
            problems.append(f"not the false delete failure: {address or '?'}: {summary[:120]}")
        elif planned.get(address) not in PLANNED[mode]:
            problems.append(f"the reviewed plan doesn't {mode} {address}")
        else:
            addresses.append(address)
    return addresses, problems


def confine(plan: Path, addresses: set[str]) -> list[str]:
    """Problems with a recovery plan that may only create the given addresses.

    Args:
        plan (Path): ``terraform show -json`` of the recovery plan.
        addresses (set[str]): The jobs whose delete falsely failed.

    Returns:
        list[str]: One line per change outside that; empty when the plan holds.
    """
    changes = {a: actions for a, actions in _changes(plan).items() if actions not in IGNORED}
    problems = [
        f"the recovery may not {'/'.join(actions)} {address}"
        for address, actions in changes.items()
        if address not in addresses or actions != ["create"]
    ]
    problems += [f"the recovery doesn't recreate {a}" for a in sorted(addresses - changes.keys())]
    return problems if addresses else ["nothing to recreate"]


def main(argv: list[str] | None = None) -> int:
    """Run one check.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when it holds, 1 when it doesn't, 2 on bad arguments.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) == 4 and args[0] == "classify" and args[1] in DELETES:
        addresses, problems = classify(args[1], Path(args[2]), Path(args[3]))
        for address in addresses:
            print(address)
    elif len(args) == 3 and args[0] == "confine":
        lines = Path(args[2]).read_text(encoding="utf-8").splitlines()
        problems = confine(Path(args[1]), {line.strip() for line in lines if line.strip()})
    else:
        print(__doc__, file=sys.stderr)
        return 2
    for problem in problems:
        print(problem, file=sys.stderr)
    return 1 if problems else 0


if __name__ == "__main__":
    raise SystemExit(main())
