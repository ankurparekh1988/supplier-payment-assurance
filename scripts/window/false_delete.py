"""azurerm's false Container Apps delete failure: whether an apply may take one more pass.

Usage:
    python scripts/window/false_delete.py classify destroy|replace <apply.jsonl> <plan.json>
    python scripts/window/false_delete.py confine <plan2.json> <addresses file>
    python scripts/window/false_delete.py intended <plan.json>

azurerm reports some Container Apps deletes as failed while polling, though Azure completes
them; the resources stay in state, and Terraform skips what depends on them.

``classify``: passes only when the apply reported at least one error and every error is that
failure, on a resource the reviewed plan deletes (``destroy``: an app or job) or replaces
(``replace``: a job only, to switch its trigger). Prints the failed addresses.

``confine``: the recovery plan only creates those addresses; anything else is refused.

``intended``: what the reviewed plan leaves (each job's trigger, each app's ingress, each
alert), to compare with the live state after the recovery.

Exit 0 when the check holds, 1 when it doesn't, 2 on bad arguments.
"""

import json
import re
import sys
from pathlib import Path
from typing import Any

POLLING = 'polling support for the Content-Type "" was not implemented'
# How azurerm's error names each type's resource: its summary's start, and the name's label.
ERRORS = {
    "azurerm_container_app_job": ("deleting Job (", "Job Name"),
    "azurerm_container_app": ("deleting Container App (", "Container App Name"),
}
# What each mode may retry.
DELETES = {
    "destroy": ("azurerm_container_app_job", "azurerm_container_app"),
    "replace": ("azurerm_container_app_job",),
}
PLANNED = {"destroy": [["delete"]], "replace": [["delete", "create"], ["create", "delete"]]}
IGNORED = (["no-op"], ["read"])


def _type(address: str) -> str:
    # module.platform.azurerm_container_app_job.this["worker"] -> azurerm_container_app_job
    parts = [p for p in address.split(".") if p.startswith("azurerm_")]
    return parts[0] if parts else ""


def _entries(log: Path) -> list[dict[str, Any]]:
    entries = []
    for line in log.read_text(encoding="utf-8").splitlines():
        try:
            entry = json.loads(line)
        except ValueError:
            continue  # init output and other plain lines
        if isinstance(entry, dict):
            entries.append(entry)
    return entries


def _changes(plan: Path) -> dict[str, list[str]]:
    data = json.loads(plan.read_text(encoding="utf-8"))
    return {c["address"]: c["change"]["actions"] for c in data.get("resource_changes", [])}


def _names(plan: Path) -> dict[tuple[str, str], list[str]]:
    # (type, name before the apply) -> addresses: how a provider error's name finds its resource.
    data = json.loads(plan.read_text(encoding="utf-8"))
    names: dict[tuple[str, str], list[str]] = {}
    for change in data.get("resource_changes", []):
        name = (change["change"].get("before") or {}).get("name")
        if name:
            names.setdefault((_type(change["address"]), name), []).append(change["address"])
    return names


def _named(summary: str, kinds: tuple[str, ...]) -> tuple[str, str] | None:
    # The false failure's (type, resource name), or None for any other error.
    for kind in kinds:
        start, label = ERRORS[kind]
        found = re.search(rf'\n{label}: "([^"]+)"\): ', summary)
        if summary.startswith(start) and POLLING in summary and found:
            return kind, found.group(1)
    return None


def classify(mode: str, log: Path, plan: Path) -> tuple[list[str], list[str]]:
    """The failed addresses when only the false delete failure occurred.

    azurerm's error names the resource only in its text, so its name finds the reviewed plan's
    address, which must be one Terraform itself reported as a failed delete.

    Args:
        mode (str): ``destroy`` or ``replace``.
        log (Path): The apply's ``terraform apply -json`` lines.
        plan (Path): ``terraform show -json`` of the saved plan that was applied.

    Returns:
        tuple[list[str], list[str]]: The failed addresses, and the problems (empty when it holds).
    """
    entries, planned, names = _entries(log), _changes(plan), _names(plan)
    errors = [e.get("diagnostic") or {} for e in entries if e.get("@level") == "error"]
    failed = {
        str(e["hook"]["resource"]["addr"])
        for e in entries
        if e.get("type") == "apply_errored" and e["hook"].get("action") == "delete"
    }
    if not errors:
        return [], ["the apply failed without reporting an error"]
    addresses, problems = [], []
    for error in errors:
        summary = str(error.get("summary", ""))
        named = _named(summary, DELETES[mode])
        matches = names.get(named, []) if named else []
        address = matches[0] if len(matches) == 1 else ""
        if not address or error.get("address", address) != address:
            problems.append(f"not the false delete failure: {summary[:160]}")
        elif planned.get(address) not in PLANNED[mode]:
            problems.append(f"the reviewed plan doesn't {mode} {address}")
        elif address not in failed:
            problems.append(f"Terraform didn't report {address}'s delete failing")
        else:
            addresses.append(address)
    problems += [f"{a}'s delete failed without the false failure" for a in failed - {*addresses}]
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


TRIGGERS = {
    "manual_trigger_config": "Manual",
    "schedule_trigger_config": "Schedule",
    "event_trigger_config": "Event",
}


def intended(plan: Path) -> list[str]:
    """What the reviewed plan leaves, in the form the live read after a recovery reports.

    Args:
        plan (Path): ``terraform show -json`` of the saved plan.

    Returns:
        list[str]: ``job <name> <trigger type>``, ``ingress <app> external|internal|none`` and
            ``alert <name>`` (its scopes must all exist), one per resource.
    """
    data = json.loads(plan.read_text(encoding="utf-8"))
    lines = []
    for change in data.get("resource_changes", []):
        after, kind = change["change"].get("after") or {}, _type(change["address"])
        if kind == "azurerm_container_app_job":
            trigger = next(t for block, t in TRIGGERS.items() if after.get(block))
            lines.append(f"job {after['name']} {trigger}")
        elif kind == "azurerm_container_app":
            ingress = after.get("ingress") or []
            exposure = (
                "none"
                if not ingress
                else "external"
                if ingress[0].get("external_enabled")
                else "internal"
            )
            lines.append(f"ingress {after['name']} {exposure}")
        elif kind == "azurerm_monitor_metric_alert":
            lines.append(f"alert {after['name']}")
    return lines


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
    elif len(args) == 2 and args[0] == "intended":
        print("\n".join(intended(Path(args[1]))))
        return 0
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
