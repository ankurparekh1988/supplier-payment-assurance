"""Reconcile one live run's evidence line with the post-run ledger snapshot, privately.

Usage:
    python -m scripts.hosted.reconcile_calls --snapshot SNAPSHOT.json --summary LINE.txt \\
        --run-ref REF --prompt dup-investigate-a5/2

The run is bound first: exactly one ``devrun:`` entity whose masked reference is the one the
owner computed (``scripts.hosted.digests run-ref``), closed, with the evidence line for the
same run and prompt. Only then are its ``res:`` documents matched to the line's calls.

``status=complete`` needs one full ``agent.run_summary`` line, a DRAFTED outcome and every
reservation matched, none UNKNOWN or SENT. A failure trail or a run with no calls is a
``diagnostic``; a matched UNKNOWN or SENT (F0 included), a mismatch, an unconfirmed stop, a
truncation or any other outcome is a ``stop``. Matching never permits continuing: every
status but complete ends the session, with no retry or next approval. Counts only.
"""

import argparse
import json
import sys
from collections import Counter
from collections.abc import Mapping
from typing import Any
from uuid import UUID

from spa.app.ai import run_ref
from spa.app.call_evidence import match_calls, traced

SUMMARY_FIELDS = (
    "run_ref", "prompt", "outcome", "code", "lookup", "lookup_member", "registered",
    "request2_binds_lookup", "calls",
)  # fmt: skip
SESSION_RULE = (
    "session: any UNKNOWN, mismatch, unconfirmed stop, truncation or unexpected outcome "
    "ends the session; no automatic retry and no next approval"
)


def _fields(line: str) -> tuple[str, dict[str, str]]:
    kind, *parts = line.strip().split(" ")
    return kind, dict(p.split("=", 1) for p in parts if "=" in p)


def reconcile(
    entities: Mapping[str, Mapping[str, Any]], line: str, expected_run: str, prompt: str
) -> dict[str, Any]:
    """Bind the run, then match its calls.

    Args:
        entities (Mapping[str, Mapping[str, Any]]): The snapshot's entities by key.
        line (str): The run's ``agent.run_summary`` or ``agent.run_trail`` line.
        expected_run (str): The masked run reference the owner computed.
        prompt (str): The prompt the approval named.

    Returns:
        dict[str, Any]: ``status`` and counts.
    """
    runs = [
        doc
        for key, doc in entities.items()
        if key.startswith("devrun:") and run_ref(UUID(str(doc["id"]))) == expected_run
    ]
    if len(runs) != 1:
        return {"status": "fail", "code": "run_count", "runs": len(runs)}
    [run] = runs
    kind, fields = _fields(line)
    if kind not in ("agent.run_summary", "agent.run_trail"):
        return {"status": "fail", "code": "no_evidence"}
    if fields.get("run_ref") != expected_run or fields.get("prompt") != prompt:
        return {"status": "fail", "code": "wrong_run"}
    if kind == "agent.run_summary" and tuple(fields) != SUMMARY_FIELDS:
        return {"status": "fail", "code": "fields"}
    if run.get("state") != "CLOSED":
        return {"status": "stop", "code": "run_open"}
    if run.get("unknown", 0) or run.get("open", 0):
        return {"status": "stop", "code": "run_holds"}  # money still held against the run
    reservations = [
        doc
        for key, doc in entities.items()
        if key.startswith("res:") and doc.get("run_id") == run["id"]
    ]
    calls = traced(line).calls
    matches = match_calls(reservations, traced(line))
    # Over every reservation of the run, traced or not: an untraced UNKNOWN still stops.
    states = Counter(str(doc.get("state")) for doc in reservations)
    counts: dict[str, Any] = {
        "calls": len(calls), "reservations": len(reservations),
        "matched": sum(m.status == "matched" for m in matches),
        "unverified": sum(m.status == "unverified" for m in matches),
        "unknown": states.get("UNKNOWN", 0), "sent": states.get("SENT", 0),
        "settled": states.get("SETTLED", 0), "outcome": run.get("outcome"),
    }  # fmt: skip
    if counts["unknown"] or counts["sent"]:
        return {"status": "stop", "code": "unknown_or_sent", **counts}
    if counts["unverified"]:
        return {"status": "fail", "code": "unverified", **counts}
    if kind == "agent.run_trail" or not calls:
        # Only a run with nothing held explains itself; it is never a clean run.
        return {"status": "diagnostic", **counts}
    if (fields["outcome"], fields["code"], run.get("outcome")) != ("DRAFTED", "none", "DRAFTED"):
        return {"status": "stop", "code": f"outcome_{fields['code']}", **counts}
    return {"status": "complete", **counts}


def main(argv: list[str] | None = None) -> int:
    """Print the reconciliation and the session rule.

    Returns:
        int: 0 only for ``complete``.
    """
    parser = argparse.ArgumentParser(prog="python -m scripts.hosted.reconcile_calls")
    parser.add_argument("--snapshot", required=True)
    parser.add_argument("--summary", required=True)
    parser.add_argument("--run-ref", required=True)
    parser.add_argument("--prompt", required=True)
    args = parser.parse_args(argv)
    with open(args.snapshot, encoding="utf-8") as f:
        entities = json.load(f)["entities"]
    with open(args.summary, encoding="utf-8") as f:
        line = f.read()
    result = reconcile(entities, line, args.run_ref, args.prompt)
    print("reconcile " + " ".join(f"{k}={v}" for k, v in result.items()))
    print(SESSION_RULE)
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
