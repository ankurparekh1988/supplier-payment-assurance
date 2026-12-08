"""Check the environment's keys are the ones a window's data was made with.

Usage:
    python -m scripts.window.keys fingerprint
    python -m scripts.window.keys check (--manifest manifest.json | --record source.json)

``fingerprint`` prints the keys' fingerprints (the checkpoint's own HMAC of a fixed label, so
no key appears), for the first window's source record. ``check`` compares the keys in
``SPA_PSEUDONYM_KEY`` and ``SPA_ENVELOPE_KEY`` with the pinned checkpoint manifest's
fingerprints, or with the first window's recorded ones: a re-run never continues with keys
rotated in between. Exit 1 on any difference or missing fingerprint.
"""

import argparse
import json
import sys
from pathlib import Path

from spa.db.checkpoint import key_fingerprints
from spa.settings import KeySettings


def main(argv: list[str] | None = None) -> int:
    """Fingerprint or check.

    Args:
        argv (list[str] | None): The arguments; defaults to the process's.

    Returns:
        int: 0 when the keys match (or were fingerprinted), 1 otherwise.
    """
    parser = argparse.ArgumentParser(prog="keys")
    steps = parser.add_subparsers(dest="step", required=True)
    steps.add_parser("fingerprint")
    check = steps.add_parser("check").add_mutually_exclusive_group(required=True)
    check.add_argument("--manifest", type=Path)
    check.add_argument("--record", type=Path)
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)
    current = key_fingerprints(KeySettings().keys())
    if args.step == "fingerprint":
        print(json.dumps(current, sort_keys=True))
        return 0
    path, field = (args.manifest, "keys") if args.manifest else (args.record, "key_fingerprints")
    pinned = json.loads(path.read_text(encoding="utf-8")).get(field)
    if not pinned:
        print("refused: no pinned key fingerprints", file=sys.stderr)
        return 1
    if pinned != current:
        changed = sorted(
            name for name in set(pinned) | set(current) if pinned.get(name) != current.get(name)
        )
        print(f"refused: the {', '.join(changed)} key differs from the window's", file=sys.stderr)
        return 1
    print("keys match the window's")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
