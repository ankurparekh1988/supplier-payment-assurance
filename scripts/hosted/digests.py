"""The owner's private digests, computed locally from values the owner holds.

Usage:
    python -m scripts.hosted.digests approval < approval.json
    python -m scripts.hosted.digests subject < subject.json
    python -m scripts.hosted.digests run-ref < run.json

It reads one JSON object from standard input and prints only the digest: the approval
(``spa.live.approval_digest``), the agent-check subject (``spa.agent_check.subject_digest``)
or a run's masked reference (``spa.app.ai.run_ref`` of ``spa.domain.ledger.run_id``). The
input is never echoed; unknown, missing or malformed fields exit 2.
"""

import json
import sys
from collections.abc import Callable
from typing import Any
from uuid import UUID

from spa.agent.prompts import PROMPTS
from spa.agent_check import subject_digest
from spa.app.ai import run_ref
from spa.app.investigations import RunRequest
from spa.domain.ledger import run_id
from spa.live import approval_digest

_UUID = ("tenant", "case", "investigation", "requester_directory", "requester_oid")


def _approval(v: dict[str, Any]) -> str:
    if v["prompt"] not in PROMPTS:
        raise ValueError("prompt")
    request = RunRequest(v["tenant"], v["case"], v["run_no"], v["requester_directory"],
                         v["requester_oid"])  # fmt: skip
    return approval_digest(request, v["prompt"])


def _subject(v: dict[str, Any]) -> str:
    return subject_digest(v["tenant"], v["investigation"], v["case"], v["requester_directory"],
                          v["requester_oid"])  # fmt: skip


def _run_ref(v: dict[str, Any]) -> str:
    return run_ref(run_id(v["tenant"], v["investigation"], v["run_no"], v["attempt"]))


_KINDS: dict[str, tuple[frozenset[str], Callable[[dict[str, Any]], str]]] = {
    "approval": (
        frozenset({"tenant", "case", "run_no", "requester_directory", "requester_oid", "prompt"}),
        _approval,
    ),
    "subject": (
        frozenset({"tenant", "investigation", "case", "requester_directory", "requester_oid"}),
        _subject,
    ),
    "run-ref": (frozenset({"tenant", "investigation", "run_no", "attempt"}), _run_ref),
}


def digest(kind: str, raw: str) -> str:
    """The digest of one JSON object.

    Args:
        kind (str): ``approval``, ``subject`` or ``run-ref``.
        raw (str): The JSON object.

    Returns:
        str: The digest.

    Raises:
        ValueError: For an unknown kind, or missing, extra or malformed fields; the message
            never holds a value.
    """
    if kind not in _KINDS:
        raise ValueError("kind")
    fields, compute = _KINDS[kind]
    value = json.loads(raw)
    if not isinstance(value, dict) or set(value) != fields:
        raise ValueError("fields")
    parsed = dict(value)
    for name in fields & set(_UUID):
        parsed[name] = UUID(str(value[name]))
    for name in fields & {"run_no", "attempt"}:
        if not isinstance(value[name], int) or isinstance(value[name], bool) or value[name] < 0:
            raise ValueError(name)
    return compute(parsed)


def main(argv: list[str] | None = None) -> int:
    """Print one digest.

    Returns:
        int: 0, or 2 for any input problem (never shown).
    """
    args = sys.argv[1:] if argv is None else argv
    try:
        if len(args) != 1:
            raise ValueError("usage")
        print(digest(args[0], sys.stdin.read()))
    except (ValueError, KeyError, TypeError) as exc:
        print(f"digests: refused ({type(exc).__name__}: {exc.args[0] if exc.args else ''})",
              file=sys.stderr)  # fmt: skip
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
