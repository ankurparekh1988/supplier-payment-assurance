"""The worst-case serialized size of a live run's requests, offline, for the qualified case.

Usage:
    python -m scripts.hosted.size_check --case-ref REF --revision N --members 2 --flags 1 \\
        --distinct-names 1 --longest-bytes 34 [--prompt direct]

The counts come from the agent-check line of the same case and revision. Only the known
synthetic pair shape is supported: two members, one flag and one distinct nonblank name of
at most 34 bytes (planted pairs share their name), for both prompts; or, with
``--prompt direct``, a name of at most 128 bytes (the Dev Evaluation's labelled pair) for the
direct prompt alone. Anything else is refused, never guessed.

For that shape it builds the A5 pair of requests and the direct smoke request through the
real pack, prompts, pinned effort, caps and chat payload code, over a mock transport, with
the worst the screening can do: a single-character redaction at every other position (the
most that survives span merging), quotes and backslashes (beyond the synthetic character set,
which agent-check reports as ``plain_names``), the widest amounts, record numbers and dates,
and the longest value of every closed code. Names with any other character are refused:
angle brackets and control characters expand further and aren't bounded here. Each
total is counted units plus ``max_completion_tokens``, against the 20,000 TPM deployment.
Local only: it uses the test harness and never makes a network call.
"""

import argparse
import asyncio
import itertools
import json
import sys
from collections.abc import Callable
from datetime import date, timedelta
from decimal import Decimal
from typing import Any

import httpx
from tests.unit.agent.example import P_A, P_B
from tests.unit.agent.memory import MemoryReads, case_row, flag_row, member_row
from tests.unit.agent.rig import Rig, answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD
from tests.unit.ai import fixtures

from spa.adapters.metered import PII_PATH
from spa.agent.prompts import A5, DIRECT
from spa.app.ai import AiOperation, Instructions
from spa.app.prices import counted_units

TPM = 20_000
MAX_NAME_BYTES = 34
"""Both prompts: the synthetic source's generated names ("Synthetic Boundary YYYYMM nnn Ltd"
is 33 bytes)."""
MAX_DIRECT_NAME_BYTES = 128
"""The direct prompt alone: room for the labelled instruction pair's name. A5 keeps the
synthetic names' bound, the only shape it is run on."""
# Wider than any synthetic value: amounts, record numbers and dates as long as they get.
_GROSS = Decimal("99999999.99")
_RECORD = 99_999_999


def _names(length: int) -> list[str]:
    """Worst cases for escaping and screening, each exactly ``length`` bytes of ASCII."""
    generated = "Synthetic Boundary 2026-12 999 Ltd"[:length].ljust(length, "9")
    return ['"' * length, "\\" * length, ('"\\' * length)[:length], generated]


# The longest value of every closed code set the pack shows.
_REASONS = ["NO_RUN", "GAP_TARGET", "CREDIT_UNRESOLVED", "MEMBER_UNTARGETED", "SCOPE_EDGE"]
_LONGEST: dict[str, dict[str, Any]] = {
    "case": {"family": "SAME_SUPPLIER", "severity": "MEDIUM", "reasons": _REASONS},
    "member": {"reversal_status": "AMBIGUOUS_CREDIT", "reversal_source": "DERIVED"},
    "flag": {"rule": "SAME_SUPPLIER_NEAR_REFERENCE", "disposition": "SUPPRESSED_REVERSAL",
             "severity": "MEDIUM", "reversal_status": "AMBIGUOUS_CREDIT"},
}  # fmt: skip


def _reads(name: str, longest_codes: bool) -> MemoryReads:
    codes = _LONGEST if longest_codes else {"case": {}, "member": {}, "flag": {}}
    members = [
        member_row(
            payment, _RECORD - n, supplier_name=name, gross=_GROSS,
            payment_date=date(2026, 12, 28) + timedelta(days=n), **codes["member"],
        )
        for n, payment in enumerate((P_A, P_B))
    ]  # fmt: skip
    rows = {
        "get_case": [case_row(amount=_GROSS, exposure=_GROSS, **codes["case"])],
        "case_members": members,
        "member_detail": members,
        "list_case_flags": [flag_row(**codes["flag"])],
    }
    return MemoryReads(rows=rows)


def _redacting(r: Rig) -> Callable[[httpx.Request], httpx.Response]:
    """The rig's provider, with PII found at every other character of every document."""
    original = r._respond

    def respond(request: httpx.Request) -> httpx.Response:
        if request.url.path.lstrip("/") != PII_PATH:
            return original(request)
        r.requests.append(request)
        docs = json.loads(request.content)["analysisInput"]["documents"]
        found = [
            (d["id"], [fixtures.entity("SWIFTCode", i, 1) for i in range(0, len(d["text"]), 2)])
            for d in docs
        ]
        return httpx.Response(200, content=fixtures.body(fixtures.pii_body(found)))

    return respond


async def _sized(
    prompt: Instructions,
    script: tuple[dict[str, Any], ...],
    name: str,
    redact: bool,
    longest_codes: bool,
) -> list[int]:
    r = await rig(*script, reads=_reads(name, longest_codes))
    if redact:
        r._respond = _redacting(r)  # type: ignore[method-assign,assignment]
    await r.run(prompt)
    chats = [a for a in r.recorder.attempts if a.operation is AiOperation.CHAT]
    if len(chats) != len(script):
        raise RuntimeError(f"{prompt.version}: {len(chats)} chat requests, not {len(script)}")
    return [counted_units(a) + json.loads(a.body)["max_completion_tokens"] for a in chats]


async def bound(
    longest_bytes: int, *, redact: bool = True, longest_codes: bool = True
) -> dict[str, int]:
    """The largest totals over every worst-case name of this length.

    Args:
        longest_bytes (int): The case's longest supplier name, in UTF-8 bytes.
        redact (bool): Simulate the worst screening; off only to measure its effect.
        longest_codes (bool): Also try the longest closed codes; off only to measure their
            effect. The longest codes make the facts longest, but the offered schema is
            largest when every claim holds, which the usual codes allow, so both are tried.

    Returns:
        dict[str, int]: ``call1``, ``call2``, ``a5`` (the two worst calls' sum) and ``direct``.
    """
    worst = {"call1": 0, "call2": 0, "a5": 0, "direct": 0}
    for name, codes in itertools.product(_names(longest_bytes), {False, longest_codes}):
        one, two = await _sized(A5, (calls(tool_call()), answer(GOOD)), name, redact, codes)
        [direct] = await _sized(DIRECT, (answer(GOOD),), name, redact, codes)
        for key, value in (("call1", one), ("call2", two), ("direct", direct)):
            worst[key] = max(worst[key], value)
    # The worst calls can come from different cases: their sum bounds any one run.
    worst["a5"] = worst["call1"] + worst["call2"]
    return worst


def supported(
    members: int,
    flags: int,
    distinct_names: int,
    longest_bytes: int,
    plain_names: int,
    prompt: str = "both",
) -> bool:
    """Whether the case has the one shape this bound covers.

    Returns:
        bool: Two members, one flag, one distinct nonblank name written only in the
        synthetic source's characters: 1 to 34 bytes for both prompts, or 1 to 128 for the
        direct prompt alone.
    """
    shape = (members, flags, distinct_names, plain_names) == (2, 1, 1, 1)
    limit = MAX_DIRECT_NAME_BYTES if prompt == "direct" else MAX_NAME_BYTES
    return shape and 1 <= longest_bytes <= limit


def main(argv: list[str] | None = None) -> int:
    """Print the bound for one qualified case and whether it fits.

    Returns:
        int: 0 when the case is supported and fits, else 1.
    """
    parser = argparse.ArgumentParser(prog="python -m scripts.hosted.size_check")
    parser.add_argument("--case-ref", required=True)
    parser.add_argument("--revision", type=int, required=True)
    parser.add_argument("--members", type=int, required=True)
    parser.add_argument("--flags", type=int, required=True)
    parser.add_argument("--distinct-names", type=int, required=True)
    parser.add_argument("--longest-bytes", type=int, required=True)
    parser.add_argument("--plain-names", type=int, required=True)
    parser.add_argument("--prompt", choices=("both", "direct"), default="both")
    args = parser.parse_args(argv)
    head = f"size case_ref={args.case_ref} revision={args.revision}"
    if args.prompt == "direct":
        head += " prompt=direct"  # the default line reads as it always has
    if not supported(
        args.members, args.flags, args.distinct_names, args.longest_bytes, args.plain_names,
        args.prompt,
    ):  # fmt: skip
        print(f"{head} supported=false fits=false")
        return 1
    totals = asyncio.run(bound(args.longest_bytes))
    if args.prompt == "direct":
        totals = {"direct": totals["direct"]}  # A5 isn't bounded at this length
    fits = all(totals[k] <= TPM for k in ("a5", "direct") if k in totals)
    shown = " ".join(f"{k}={v}" for k, v in totals.items())
    print(f"{head} supported=true {shown} limit={TPM} fits={str(fits).lower()}")
    return 0 if fits else 1


if __name__ == "__main__":
    sys.exit(main())
