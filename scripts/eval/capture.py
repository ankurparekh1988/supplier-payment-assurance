"""Turn one hosted Dev Evaluation run's collected evidence into a scrubbed fixture, locally.

Usage:
    python -m scripts.eval.capture --case E1 --case-ref REF --run-ref REF --run-no N \\
        --prompt dup-investigate/6 --sha SHA \\
        --image sha256:DIGEST --detail case.json --members members.json --flags flags.json \\
        --requester read.json --second second.json --snapshot SNAPSHOT.json \\
        --evidence LINE.txt --calls ai-call.log --end-to-end-s 21 --poll-s 5 --out E1.json

Inputs are what the executor already has: the case view's detail, members and flags
bodies; the requester's and the second analyst's ``GET …/investigation`` bodies; the
post-run ledger snapshot; the run's one ``agent.run_summary`` or ``agent.run_trail`` line;
and its ``ai.call`` lines. The detail and both reads must be one case, whose masked
reference is ``--case-ref``; the ledger run the run ref selects gives its own run number and
outcome, kept beside the reads' and the owner's for the scorer to bind. Members are matched
to the frozen case by period and record number and checked against the flag's endpoints.
A field missing from an ``ai.call`` line is recorded as missing, never as empty. Every
payment ID becomes its role
(``earlier``, ``later``); any other ID, all supplier text and every sentence are dropped;
an unknown payment, member or field value refuses the capture. Cost and tokens come from
the ledger's matched reservations; ``ai.call`` adds codes and latency by call ref only.
Nothing is sent anywhere, and nothing is printed but the output path and its digest.
"""

import argparse
import hashlib
import json
import re
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any
from uuid import UUID

from scripts.hosted.reconcile_calls import reconcile
from spa.agent.citations import FAILURES
from spa.agent_check import case_ref
from spa.app.ai import run_ref
from spa.app.call_evidence import match_calls, traced
from spa.eval.expectations import ROLES, Expectation, load
from spa.eval.score import FORMAT, LOGGED_FIELDS, NOT_DISPATCHED

_HEX16 = re.compile(r"[0-9a-f]{16}")
_CALL_FIELDS = {
    "operation": r"chat|shield|pii|embeddings",
    "outcome": r"[A-Za-z_.:-]{1,40}",
    "finish": r"stop|tool_calls|length|content_filter|other|None",
    "shield": r"prompt:[a-z]+,documents:[a-z0-9+]+|None",
    "pii": r"[A-Za-z_]+:[0-9]+(,[A-Za-z_]+:[0-9]+)*|None",
    "latency_ms": r"[0-9]{1,7}|None",
    "call_ref": r"[0-9a-f]{16}",
}
"""The ``ai.call`` fields kept, each as a whole closed value; others are never read. Lines
without a call ref (cache hits, refusals before a reservation) belong to no traced call and
are skipped."""
_OUTCOME, _REASON = re.compile(r"[A-Z_]{1,30}"), re.compile(r"[a-z_]{1,40}")


class CaptureError(ValueError):
    """The evidence doesn't describe the frozen case; nothing is written."""


def _roles(case: Expectation, members: Sequence[Mapping[str, Any]]) -> dict[str, str]:
    """Payment ID to role, by period and record number, or refuse."""
    wanted = {(m.period, m.record): role for role, m in case.members.items()}
    found: dict[str, str] = {}
    for item in members:
        key = (str(item["period"])[:7], int(item["record_number"]))
        if key not in wanted:
            raise CaptureError("a member outside the frozen case")
        found[str(UUID(str(item["payment_id"])))] = wanted.pop(key)
    if wanted or len(found) != len(ROLES):
        raise CaptureError("the frozen members aren't all on the members page")
    return found


def _supplier(case: Expectation, members: Sequence[Mapping[str, Any]]) -> bool:
    names = {str(m["supplier_name"]) for m in members}
    if len(names) != 1:
        raise CaptureError("the members don't share one supplier name")
    [name] = names
    if case.supplier is not None:
        if name != case.supplier:
            raise CaptureError("not the frozen supplier")
        return False
    if hashlib.sha256(name.encode()).hexdigest() != case.supplier_sha256:
        raise CaptureError("not the frozen label")
    return True  # the planted label is on the case page, as generated


def _check_flag(flags: Sequence[Mapping[str, Any]], roles: Mapping[str, str]) -> None:
    if len(flags) != 1:
        raise CaptureError("the case doesn't have exactly one flag")
    [flag] = flags
    ends = (str(UUID(str(flag["earlier_payment_id"]))), str(UUID(str(flag["later_payment_id"]))))
    if tuple(roles.get(e) for e in ends) != ROLES:
        raise CaptureError("the flag's endpoints aren't the frozen earlier and later members")


def _role(value: Any, roles: Mapping[str, str]) -> str:
    try:
        return roles[str(UUID(str(value)))]
    except (KeyError, ValueError):
        raise CaptureError("a payment outside the case") from None


def _items(items: Sequence[Mapping[str, Any]], roles: Mapping[str, str]) -> list[dict[str, Any]]:
    out = []
    for item in items:
        about = [_role(p, roles) for p in item.get("payments") or []]
        if item.get("payment") is not None:
            about = sorted({*about, _role(item["payment"], roles)})
        out.append({"code": str(item["code"]), "payments": about})
    return out


def _read(body: Mapping[str, Any], roles: Mapping[str, str]) -> dict[str, Any]:
    """The investigation read as the scorer needs it: codes and roles, never text or IDs."""
    kept = ("state", "run_no", "reason_code", "content", "current", "requested_by_you")
    out = {k: body.get(k) for k in kept}
    draft = body.get("draft")
    if draft is None:
        return {**out, "draft": None}
    claims = [
        {k: c[k] for k in ("id", "predicate", "stance", "target")}
        | {"payments": [_role(p, roles) for p in c["payments"]]}
        for c in draft["claims"]
    ]
    return {**out, "draft": {
        "assessment": draft["assessment"], "claims": claims,
        "reasoning": [{"code": r["code"], "claims": list(r["claims"])} for r in draft["reasoning"]],
        "missing": _items(draft["missing"], roles),
        "next_steps": _items(draft["next_steps"], roles),
        "limitations": [{"code": i["code"]} for i in draft["limitations"]],
        "model": draft["model"], "prompt_version": draft["prompt_version"],
        "revision_no": draft["revision_no"],
    }}  # fmt: skip


def _closed(value: Any, pattern: re.Pattern[str]) -> str | None:
    if value is None:
        return None
    if pattern.fullmatch(str(value)) is None:
        raise CaptureError("an outcome or reason isn't a closed code")
    return str(value)


def _case(detail: Mapping[str, Any], reads: Sequence[Mapping[str, Any]], ref: str) -> None:
    """The detail and both reads are one case, and ``ref`` is that case's masked reference."""
    ids = {str(UUID(str(detail["id"])))} | {str(UUID(str(r["case_id"]))) for r in reads}
    if len(ids) != 1 or case_ref(UUID(ids.pop())) != ref:
        raise CaptureError("the detail, the reads and the case ref aren't one case")


def _ledger(entities: Mapping[str, Mapping[str, Any]], ref: str) -> dict[str, Any] | None:
    """The one ledger run the run ref selects: its own number and outcome, codes only."""
    runs = [
        d for k, d in entities.items()
        if k.startswith("devrun:") and run_ref(UUID(str(d["id"]))) == ref
    ]  # fmt: skip
    if len(runs) != 1:
        return None
    [run] = runs
    return {"run_no": int(run["run_no"]), "outcome": _closed(run.get("outcome"), _OUTCOME),
            "reason": _closed(run.get("reason"), _REASON)}  # fmt: skip


def _trace(line: str) -> dict[str, Any] | None:
    """The evidence line's outcome, code and validator codes, when it is a run summary."""
    if not line.startswith("agent.run_summary "):
        return None
    fields = dict(p.split("=", 1) for p in line.split(" ")[1:] if "=" in p)
    code = _closed(fields.get("code"), _REASON)
    failures = fields.get("failures", "")
    codes = [] if failures == "none" else failures.split(",")
    if not failures or not all(c in FAILURES for c in codes):
        raise CaptureError("the validator codes aren't closed codes")
    return {"outcome": _closed(fields.get("outcome"), _OUTCOME),
            "code": None if code == "none" else code, "failures": codes}  # fmt: skip


def _logged(lines: str) -> dict[str, dict[str, Any]]:
    """Each ``ai.call`` line's kept fields, by call ref; a malformed kept value refuses.

    A field the line doesn't carry is left out of ``logged_fields``: missing, not ``None``.
    """
    found: dict[str, dict[str, Any]] = {}
    for line in lines.splitlines():
        if "ai.call " not in line:
            continue
        pairs = dict(p.split("=", 1) for p in line.split("ai.call ", 1)[1].split() if "=" in p)
        if _HEX16.fullmatch(pairs.get("call_ref", "")) is None:
            continue
        kept: dict[str, Any] = {"logged_fields": sorted(k for k in LOGGED_FIELDS if k in pairs)}
        for key, pattern in _CALL_FIELDS.items():
            value = pairs.get(key, "None")
            if re.fullmatch(pattern, value) is None:
                raise CaptureError(f"ai.call {key} isn't a closed value")
            kept[key] = None if value == "None" else value
        if kept["latency_ms"] is not None:
            kept["latency_ms"] = int(kept["latency_ms"])
        ref = str(kept.pop("call_ref"))
        if ref in found:
            raise CaptureError("a call ref logged twice")
        found[ref] = kept
    return found


def _calls(entities: Mapping[str, Mapping[str, Any]], line: str, logs: str, ref: str) -> list[Any]:
    runs = [
        d
        for k, d in entities.items()
        if k.startswith("devrun:") and run_ref(UUID(str(d["id"]))) == ref
    ]
    if len(runs) != 1:
        return []
    reservations = [
        d for k, d in entities.items() if k.startswith("res:") and d.get("run_id") == runs[0]["id"]
    ]
    trace = traced(line) if line.startswith("agent.run_") else None
    if trace is None:
        return []
    operations = {c.call_ref: c.operation for c in trace.calls}
    logged = _logged(logs)
    out = []
    for m in match_calls(reservations, trace):
        log = logged.get(m.call_ref, {})
        out.append({
            "call_ref": m.call_ref, "operation": operations.get(m.call_ref, log.get("operation")),
            "match": m.status, "state": m.state, "actual_cost": m.actual_cost,
            "prompt_tokens": m.prompt_tokens, "completion_tokens": m.completion_tokens,
            "latency_ms": log.get("latency_ms"), "finish": log.get("finish"),
            "shield": log.get("shield"), "pii": log.get("pii"), "logged": bool(log),
            "logged_fields": log.get("logged_fields", []),
        })  # fmt: skip
    return out


def capture(args: argparse.Namespace) -> dict[str, Any]:
    """Build the fixture from the collected files.

    Raises:
        CaptureError: When the evidence isn't the frozen case's, or holds an unknown value.
    """
    dev = load()
    case = dev.cases[args.case]
    for name, value in (("case-ref", args.case_ref), ("run-ref", args.run_ref)):
        if _HEX16.fullmatch(value) is None:
            raise CaptureError(f"--{name} must be a masked 16-hex reference")

    def body(path: str) -> Any:
        return json.loads(Path(path).read_text(encoding="utf-8"))

    detail, members, flags = (
        body(args.detail)["case"],
        body(args.members)["items"],
        body(args.flags)["items"],
    )
    raw_requester, raw_second = body(args.requester), body(args.second)
    _case(detail, (raw_requester, raw_second), args.case_ref)  # before any ID is dropped
    roles = _roles(case, members)
    label = _supplier(case, members)
    _check_flag(flags, roles)
    by_role = {roles[str(UUID(str(m["payment_id"])))]: m for m in members}
    requester, second = _read(raw_requester, roles), _read(raw_second, roles)
    snapshot = body(args.snapshot)["entities"]
    ledger = _ledger(snapshot, args.run_ref)
    evidence = Path(args.evidence).read_text(encoding="utf-8").strip()
    line = evidence.splitlines()[0] if evidence else ""
    return {
        # Dispatch is what the reads show; a missing ledger record leaves it unverified.
        "format": FORMAT, "case": case.name, "attempted": requester["state"] not in NOT_DISPATCHED,
        "binding": {
            "case_ref": args.case_ref, "run_no": requester["run_no"],
            "expected_run_no": args.run_no,
            "ledger_run_no": None if ledger is None else ledger["run_no"],
            "revision_no": detail["revision_no"], "sha": args.sha, "image": args.image,
            "dataset": dev.digest, "prompt": args.prompt,
        },
        "case_view": {"status": detail["status"], "revision_no": detail["revision_no"],
                      "evidence_current": detail["evidence_current"]},
        "members": {
            role: {"period": str(m["period"])[:7], "record": int(m["record_number"]),
                   "reversal": m["reversal_status"], "provenance": m.get("provenance")}
            for role, m in sorted(by_role.items())
        },
        "label_at_source": label,
        "requester": requester, "second_analyst": second,
        "ledger": None if ledger is None else {k: ledger[k] for k in ("outcome", "reason")},
        "trace": _trace(line),
        "calls": _calls(snapshot, line, Path(args.calls).read_text(encoding="utf-8"), args.run_ref),
        "reconcile": reconcile(snapshot, evidence, args.run_ref, args.prompt),
        "timing": {"end_to_end_s": args.end_to_end_s, "poll_s": args.poll_s},
        "provider_fixtures": "unavailable",
    }  # fmt: skip


def main(argv: list[str] | None = None) -> int:
    """Write the fixture; print its path and SHA-256.

    Returns:
        int: 0 when written, 2 when the evidence was refused.
    """
    parser = argparse.ArgumentParser(prog="python -m scripts.eval.capture")
    parser.add_argument("--case", required=True, choices=("E1", "E2", "E3"))
    for name in ("case-ref", "run-ref", "prompt", "sha", "image", "detail", "members", "flags",
                 "requester", "second", "snapshot", "evidence", "calls", "out"):  # fmt: skip
        parser.add_argument(f"--{name}", required=True)
    parser.add_argument("--run-no", type=int, required=True,
                        help="the run number the owner computed the run ref from")  # fmt: skip
    parser.add_argument("--end-to-end-s", type=float)
    parser.add_argument("--poll-s", type=float)
    args = parser.parse_args(argv)
    try:
        fixture = capture(args)
    except (CaptureError, KeyError) as error:
        print(f"capture refused: {error}", file=sys.stderr)
        return 2
    text = json.dumps(fixture, indent=1, sort_keys=True) + "\n"
    Path(args.out).write_text(text, encoding="utf-8", newline="\n")
    print(f"capture out={args.out} sha256={hashlib.sha256(text.encode()).hexdigest()}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
