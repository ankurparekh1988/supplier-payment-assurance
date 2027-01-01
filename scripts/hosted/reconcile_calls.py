"""Reconcile one live run's evidence line with the post-run ledger snapshot, privately.

Usage:
    python -m scripts.hosted.reconcile_calls --snapshot SNAPSHOT.json --summary LINE.txt \\
        --run-ref REF --prompt dup-investigate-a5/6

The run is bound first: exactly one ``devrun:`` entity whose masked reference is the one the
owner computed (``scripts.hosted.digests run-ref``), closed, with the evidence line for the
same run and prompt. Only then are its ``res:`` documents matched to the line's calls.

``status=complete`` needs exactly one ``agent.run_summary`` line whose fields are each
present once and well formed, a DRAFTED outcome, every reservation matched and settled, and
the supported shape's evidence: screening before the first chat (Shield and PII, or for a
case with no supplier text one Shield call settled for one record and no PII call), the
prompt's chat ordinals (A5 and rule 1 and 2, direct 1), committed registration, for A5 only
a released lookup of the flag's later member bound into request two, and for the rule prompt
only its one rule lookup. A line from before the ``rules`` and ``texts`` fields reads as
no rule lookup and needs both screening calls. A failure
trail or a run with no calls is a ``diagnostic``; a matched UNKNOWN or SENT (F0 included), a
mismatch, an unconfirmed stop, a truncation, any other outcome or unexpected evidence is a
``stop``.
Citation validity is the validator's, not this tool's. Matching never permits continuing:
every status but complete ends the session, with no retry or next approval. Counts only.
"""

import argparse
import json
import re
import sys
from collections import Counter
from collections.abc import Mapping, Sequence
from typing import Any
from uuid import UUID

from spa.agent.citations import FAILURES
from spa.agent.prompts import A5, DIRECT, RULE
from spa.app.ai import call_ref, run_ref
from spa.app.call_evidence import TracedCall, match_calls, traced
from spa.domain.rules import TOPICS

SUMMARY_FIELDS = (
    "run_ref", "prompt", "outcome", "code", "failures", "lookup", "lookup_member",
    "registered", "request2_binds_lookup", "rules", "texts", "calls",
)  # fmt: skip
EARLIER_SUMMARY_FIELDS = tuple(f for f in SUMMARY_FIELDS if f not in ("rules", "texts"))
"""The layout before the rule lookup's and text count's fields: ``rules=none``, and text
is taken as shown, so both checks are required."""
TRAIL_FIELDS = ("run_ref", "prompt", "calls")
_REF = r"[0-9a-f]{16}"
_FAILURE = "(?:" + "|".join(FAILURES) + ")"  # grouped, so each code is matched whole
_CALL = rf"(s:(shield|pii|embeddings)|[1-9][0-9]*:chat):{_REF}"
_LOOKUP = "(?:" + "|".join(TOPICS) + "):[0-9]+"
FORMATS = {
    "run_ref": _REF, "prompt": "|".join(re.escape(p.version) for p in (A5, DIRECT, RULE)),
    "outcome": "[A-Z_]+", "code": "[a-z_]+", "failures": rf"none|{_FAILURE}(,{_FAILURE})*",
    "lookup": "released|refused|not_released|none",
    "lookup_member": "flag_later|flag_earlier|other|ambiguous|none",
    "registered": "committed|none", "request2_binds_lookup": "true|false",
    "rules": rf"none|{_LOOKUP}(,{_LOOKUP})*", "texts": "none|0|[1-9][0-9]*",
    "calls": rf"none|{_CALL}(,{_CALL})*",
}  # fmt: skip
"""Each field's whole value; anything else is refused before it is used or printed."""
EXPECTED = {
    A5.version: ([1, 2], {"lookup": "released", "lookup_member": "flag_later",
                          "request2_binds_lookup": "true", "rules": "none"}),
    DIRECT.version: ([1], {"lookup": "none", "lookup_member": "none",
                           "request2_binds_lookup": "false", "rules": "none"}),
    RULE.version: ([1, 2], {"lookup": "none", "lookup_member": "none",
                            "request2_binds_lookup": "false"}),
}  # fmt: skip
"""Per prompt: the chat ordinals and the lookup fields of the supported shape. The rule
prompt's one lookup must also appear, with any count: none found is its stated gap."""
OPERATIONS = frozenset({"shield", "pii", "chat"})
"""The only operations either prompt's run makes."""
SESSION_RULE = (
    "session: any UNKNOWN, mismatch, unconfirmed stop, truncation or unexpected outcome "
    "ends the session; no automatic retry and no next approval"
)


def _fields(line: str) -> tuple[str, dict[str, str]] | None:
    """The line's kind and fields, or None unless every field is known, once and well formed."""
    kind, *parts = line.strip().split(" ")
    pairs = [p.split("=", 1) for p in parts]
    if any(len(pair) != 2 for pair in pairs):
        return None
    fields = dict(pairs)
    if len(fields) != len(pairs) or any(
        k not in FORMATS or re.fullmatch(FORMATS[k], v) is None for k, v in fields.items()
    ):
        return None
    return kind, fields


def _screened(
    fields: Mapping[str, str], calls: Sequence[TracedCall], docs: Mapping[str, Mapping[str, Any]]
) -> bool:
    """Whether the run's screening before its first chat is the one its text requires.

    With supplier text shown, Shield and PII both ran. With none (a published case), Shield
    ran once, for the empty question alone: the ledger settled it for exactly one record,
    which any screened text would have exceeded, and no PII call ran at all.
    """
    first_chat = next((n for n, c in enumerate(calls) if c.operation == "chat"), len(calls))
    before = [c.operation for c in calls[:first_chat]]
    if fields.get("texts") != "0":
        return {"shield", "pii"} <= set(before)
    if before != ["shield"] or any(c.operation == "pii" for c in calls):
        return False
    shield = docs.get(calls[0].call_ref, {})
    return (shield.get("quota_units"), shield.get("records")) == (1, 1)


def _evidence(
    fields: Mapping[str, str], calls: Sequence[TracedCall], docs: Mapping[str, Mapping[str, Any]]
) -> str | None:
    """The first way the drafted run differs from the supported shape, or None."""
    if any(c.operation not in OPERATIONS for c in calls):
        return "evidence_operations"  # neither prompt makes any other call
    chats, lookup = EXPECTED[fields["prompt"]]
    if [c.request_no for c in calls if c.operation == "chat"] != chats or not _screened(
        fields, calls, docs
    ):
        return "evidence_calls"
    if any(fields[k] != v for k, v in lookup.items()):
        return "evidence_lookup"  # which member was looked up, never whether it was cited
    if fields["prompt"] == RULE.version and fields["rules"].count(":") != 1:
        return "evidence_lookup"  # exactly one rule lookup, whatever it found
    if fields["registered"] != "committed":
        return "evidence_registered"
    return None


def reconcile(
    entities: Mapping[str, Mapping[str, Any]], evidence: str, expected_run: str, prompt: str
) -> dict[str, Any]:
    """Bind the run, then match its calls.

    Args:
        entities (Mapping[str, Mapping[str, Any]]): The snapshot's entities by key.
        evidence (str): The collected evidence: one ``agent.run_summary`` or
            ``agent.run_trail`` line; blank lines are ignored, a second line is refused.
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
    lines = [text for text in evidence.splitlines() if text.strip()]
    if len(lines) > 1:
        return {"status": "fail", "code": "lines", "lines": len(lines)}
    line = lines[0] if lines else ""
    kind = line.strip().split(" ", 1)[0]
    if kind not in ("agent.run_summary", "agent.run_trail"):
        return {"status": "fail", "code": "no_evidence"}
    parsed = _fields(line)
    if parsed is None:
        return {"status": "fail", "code": "fields"}
    _, fields = parsed
    if fields.get("run_ref") != expected_run or fields.get("prompt") != prompt:
        return {"status": "fail", "code": "wrong_run"}
    wanted = (
        (SUMMARY_FIELDS, EARLIER_SUMMARY_FIELDS) if kind == "agent.run_summary" else (TRAIL_FIELDS,)
    )
    if tuple(fields) not in wanted:
        return {"status": "fail", "code": "fields"}
    if kind == "agent.run_summary":
        fields.setdefault("rules", "none")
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
    if fields["failures"] != "none":
        return {"status": "stop", "code": "evidence_failures", **counts}  # shown and refused
    if counts["settled"] != len(reservations):
        return {"status": "stop", "code": "evidence_settled", **counts}
    # Every call is matched to exactly one of these by now, so its reference names it.
    docs = {call_ref(str(doc["id"])): doc for doc in reservations}
    unexpected = _evidence(fields, calls, docs)
    if unexpected is not None:
        return {"status": "stop", "code": unexpected, **counts}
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
        evidence = f.read()
    result = reconcile(entities, evidence, args.run_ref, args.prompt)
    print("reconcile " + " ".join(f"{k}={v}" for k, v in result.items()))
    print(SESSION_RULE)
    return 0 if result["status"] == "complete" else 1


if __name__ == "__main__":
    sys.exit(main())
