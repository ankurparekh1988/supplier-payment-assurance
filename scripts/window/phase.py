"""Where a re-run window open resumes, from the database's state and the window's records.

Usage: python -m scripts.window.phase --epoch E --relations N [--state "window ..."]
       [--source record.json] [--verified record.json]

Prints ``restore`` (the database is empty: restore the pinned or latest proved checkpoint),
``verify`` (restored, not yet verified: verify the pinned checkpoint, no second restore) or
``start`` (verified, or the first window: continue from begin-restore, which resumes). The
records are the create-only ``<epoch>/restore-source.json`` and ``restore-verified.json``
the open writes. Anything else exits 1, naming why: a window already OPEN, CLOSING or
CLOSED in this epoch is closed, never reopened, and unknown data is never reset here.
"""

import argparse
import json
import re
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

_STATE = re.compile(r"^window (RESTORING|OPEN|CLOSING|CLOSED) epoch=(\S+) seq=\d+")


class PhaseError(Exception):
    """The open can't resume from what it sees; attended."""


@dataclass(frozen=True, slots=True)
class Records:
    """The window's restore records, as read.

    Attributes:
        source (dict[str, Any] | None): What was pinned to restore, if recorded.
        verified (dict[str, Any] | None): The verified restore, if recorded.
    """

    source: dict[str, Any] | None
    verified: dict[str, Any] | None


_PIN_KEYS = ("epoch", "generation", "proof_sha256")


def _verified(epoch: str, records: Records, run_prefix: str) -> bool:
    """Whether the window's verified-restore record proves its pinned restore was verified.

    Args:
        epoch (str): This window's epoch.
        records (Records): The window's restore records.
        run_prefix (str): The URL prefix of this repository's workflow runs.

    Returns:
        bool: True when the record names this epoch and exactly the pinned source.

    Raises:
        PhaseError: For a record that is malformed or contradicts the pinned source.
    """
    source, verified = records.source or {}, records.verified
    if source.get("source") == "restored" and not all(source.get(k) for k in _PIN_KEYS):
        raise PhaseError(f"the pinned source is incomplete: {records.source}")
    if verified is None:
        return False
    if source.get("source") != "restored":
        raise PhaseError("a verified-restore record without a pinned restored source")
    try:
        at = datetime.fromisoformat(str(verified.get("verified_at")).replace("Z", "+00:00"))
    except ValueError:
        raise PhaseError("the verified-restore record has no valid time") from None
    if (
        verified.get("epoch") != epoch
        or verified.get("source") != source
        or at.tzinfo is None
        or not str(verified.get("run") or "").startswith(run_prefix)
    ):
        raise PhaseError("the verified-restore record contradicts this window's pinned source")
    return True


def decide(
    epoch: str,
    relations: int,
    state: str | None,
    records: Records,
    *,
    run_prefix: str = "https://",
) -> str:
    """Decide where this open resumes.

    Args:
        epoch (str): This window's epoch.
        relations (int): Relations in the ``spa`` and ``auth`` schemas.
        state (str | None): ``python -m spa.db.window state`` output, when there are any.
        records (Records): The window's restore records.
        run_prefix (str): The URL prefix of this repository's workflow runs, which must have
            written the verified-restore record.

    Returns:
        str: ``restore``, ``verify`` or ``start``.

    Raises:
        PhaseError: Naming why the open stops.
    """
    source = (records.source or {}).get("source")
    if source not in (None, "first", "restored"):
        raise PhaseError(f"unreadable restore record: {records.source}")
    verified = _verified(epoch, records, run_prefix)
    if relations == 0 and state is None:
        if verified:
            raise PhaseError("the restore was verified, yet the database is empty: attended")
        return "restore"
    match = _STATE.match(state or "")
    if match is None:
        raise PhaseError(f"the database holds data but no readable window state ({state})")
    current, current_epoch = match.groups()
    if current_epoch == epoch and current != "RESTORING":
        raise PhaseError(
            f"the window is already {current} in this epoch: close it (window-close); "
            "an open never runs again on a window that has started"
        )
    if source is None:
        raise PhaseError("the database holds data but this window recorded no restore source")
    verified = verified or source == "first"
    if current == "RESTORING":
        if current_epoch != epoch:
            raise PhaseError(f"the database is restoring another epoch ({current_epoch})")
        if not verified:
            raise PhaseError("begin-restore ran without a verified restore record")
        return "start"
    # A new window starts only from CLOSED: the restored checkpoint (or the first window's
    # empty migration), not yet begun.
    if current != "CLOSED":
        raise PhaseError(f"the database's window is {current}, not CLOSED ({state})")
    if source == "first":
        if current_epoch != "None":
            raise PhaseError(f"a first window holds another window's state ({state})")
        return "start"
    if current_epoch != (records.source or {}).get("epoch"):
        raise PhaseError(f"the database isn't the pinned checkpoint ({state})")
    if current_epoch == "None":
        raise PhaseError("a restore was pinned but the database was migrated empty")
    return "start" if verified else "verify"


def _read(path: Path | None) -> dict[str, Any] | None:
    return None if path is None else dict(json.loads(path.read_text(encoding="utf-8")))


def main(argv: list[str] | None = None) -> int:
    """Print the phase.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 with the phase printed, 1 when the open must stop.
    """
    parser = argparse.ArgumentParser(prog="phase")
    parser.add_argument("--epoch", required=True)
    parser.add_argument("--relations", type=int, required=True)
    parser.add_argument("--state")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--verified", type=Path)
    parser.add_argument("--run-prefix", default="https://")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    records = Records(_read(args.source), _read(args.verified))
    try:
        print(decide(args.epoch, args.relations, args.state, records, run_prefix=args.run_prefix))
    except PhaseError as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
