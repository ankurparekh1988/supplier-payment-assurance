"""Whether a failed destroy may take one more pass.

Usage:
    python scripts/window/destroy_retry.py <apply.jsonl>

azurerm reports some Container Apps deletes as failed while polling, though Azure completes
them; the resources stay in state, and Terraform skips everything that depends on them. A
second pass (refresh, then the same proved destroy) finishes the window. Any other error, or
none reported, stops: exit 0 when only that failure occurred, 1 otherwise.
"""

import json
import sys
from pathlib import Path
from typing import Any

FALSE_FAILURE = 'polling support for the Content-Type "" was not implemented'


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


def retryable(log: Path) -> tuple[bool, list[str]]:
    """Whether every error in a ``terraform apply -json`` log is the false delete failure.

    Args:
        log (Path): The apply's JSON lines.

    Returns:
        tuple[bool, list[str]]: True when at least one error occurred and all were that
            failure; one line per error either way.
    """
    errors = _errors(log)
    lines = []
    ok = bool(errors)
    for error in errors:
        text = f"{error.get('summary', '')} {error.get('detail', '')}"
        known = FALSE_FAILURE in text
        ok = ok and known
        kind = "false delete failure" if known else "other error"
        lines.append(f"{kind}: {error.get('address', '?')}")
    return ok, lines


def main(argv: list[str] | None = None) -> int:
    """Check one apply log.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when a second pass may run, 1 when not, 2 on bad arguments.
    """
    args = sys.argv[1:] if argv is None else argv
    if len(args) != 1:
        print(__doc__, file=sys.stderr)
        return 2
    ok, lines = retryable(Path(args[0]))
    for line in lines:
        print(line)
    if not ok:
        print("Not only the provider's false delete failure: escalate.", file=sys.stderr)
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
