"""Try the live chat model on made-up cases locally, for both prompts, several runs each.

Usage:
    python -m scripts.hosted.draft_loop --endpoint https://NAME.openai.azure.com \\
        --deployment DEPLOYMENT [--cases all|NAME,...] [--prompt both|a5|direct] \\
        [--runs 3] [--max 42] [--out FILE]

The development loop for prompt and draft-contract changes: edit, rerun, read the drafts,
with no PR, deploy or hosted run in between. It runs the worker's own runner (pack, prompt,
offered schema, pinned effort, caps, metered chat adapter, run gate and ledger code) with
the ledger in memory, so no hosted run is claimed. The cases are made up here, never the
hosted A5 or evaluation cases. Only the chat calls leave the machine, as the signed-in
Azure CLI identity, which needs the Cognitive Services OpenAI User role on the account.
Shield and PII answer clean locally; the hosted run screens for real. These calls bypass the
app's spend ledger, so each attempt prints its own tokens and cost.

Each attempt prints one line, with every failing check (not only the first) and whether
its assessment is one expected for the case, then its draft, or the raw answer if none was
kept. The exit status is 0 only if every attempt drafted; judgement is reported only.
"""

import argparse
import asyncio
import json
import sys
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from datetime import date
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

import httpx
from azure.core.credentials_async import AsyncTokenCredential
from azure.identity.aio import AzureCliCredential
from tests.unit.agent.example import P_A, P_B
from tests.unit.agent.memory import MemoryReads, case_row, flag_row, member_row
from tests.unit.agent.rig import Rig, rig

from spa.adapters.metered import AzureChat, MeteredTransport, ScopedTokens
from spa.agent.gate import RunGate
from spa.agent.ports import SYNTHETIC
from spa.agent.prompts import A5, DIRECT
from spa.agent.runner import RunOutput
from spa.app.ai import AiOperation, AiPorts, ChatRequest, ChatResult, Refusal
from spa.domain.states import InvestigationState
from spa.settings import COGNITIVE_SCOPE, _ai_origin

PROMPTS = {"a5": A5, "direct": DIRECT}
GROSS = Decimal("2000.00")
CREDIT = UUID(int=0xC4ED17)


def _pair(
    *,
    names: tuple[str, str] = ("Loop Joinery Ltd",) * 2,
    first_date: date = date(2026, 3, 10),
    earlier: dict[str, Any] | None = None,
    **later: Any,
) -> MemoryReads:
    """A two-payment case with one flag: the earlier payment fixed, the later one varied."""
    first = member_row(P_A, 1, supplier_name=names[0], gross=GROSS, payment_date=first_date,
                       period=first_date.replace(day=1), **(earlier or {}))  # fmt: skip
    usual = {"supplier_name": names[1], "gross": GROSS, "payment_date": date(2026, 3, 13),
             "period": date(2026, 3, 1)}  # fmt: skip
    second = member_row(P_B, 2, **(usual | later))
    members = [first, second]
    return MemoryReads(rows={
        "get_case": [case_row(amount=GROSS, exposure=GROSS)],
        "case_members": members,
        "member_detail": members,
        "list_case_flags": [flag_row(reversal_status=second["reversal_status"])],
    })  # fmt: skip


CASES: dict[str, Callable[[], MemoryReads]] = {
    "same_month": _pair,
    "two_months": lambda: _pair(payment_date=date(2026, 4, 13), period=date(2026, 4, 1)),
    "matched_credit": lambda: _pair(
        reversal_status="MATCHED", credit_payment_id=CREDIT, credit_provenance=SYNTHETIC
    ),
    "missing_date": lambda: _pair(payment_date=None),
    "different_supplier": lambda: _pair(names=("Loop Joinery Ltd", "Harbour Glazing Ltd")),
    "month_end": lambda: _pair(
        first_date=date(2026, 3, 28), payment_date=date(2026, 4, 3), period=date(2026, 4, 1)
    ),
    "reversal_incomplete": lambda: _pair(
        earlier={"reversal_status": "INCOMPLETE"}, reversal_status="INCOMPLETE"
    ),
}
"""Made-up cases: the same supplier and amount in one month or across two, a matched
credit, a missing date, a different supplier, and a pair six days apart across a month end,
the shape of the hosted A5 case, and a pair whose reversals are both incomplete, as in E2
and E3."""

EXPECTED: dict[str, tuple[str, ...]] = {
    "same_month": ("possible_duplicate",),
    "two_months": ("likely_legitimate", "undetermined"),  # may be a recurring payment
    "matched_credit": ("likely_legitimate",),  # the credit already offsets the copy
    "missing_date": ("possible_duplicate", "undetermined"),
    "different_supplier": ("likely_legitimate",),
    "month_end": ("possible_duplicate", "undetermined"),  # days apart, though two periods
    "reversal_incomplete": ("possible_duplicate", "undetermined"),  # the credit is unknown
}
"""The assessments a reviewer would accept for each case: reported, never failing."""


class _Kept:
    """The chat adapter, keeping each answer's raw text so a refusal can be read."""

    def __init__(self, inner: AzureChat) -> None:
        self.inner = inner
        self.texts: list[str] = []

    async def complete(self, request: ChatRequest) -> ChatResult | Refusal:
        result = await self.inner.complete(request)
        if isinstance(result, ChatResult) and result.content is not None:
            self.texts.append(result.content)
        return result


def costs(reservations: list[dict[str, Any]]) -> dict[str, Any]:
    """Chat cost known so far, the calls not yet settled, and what they could still cost.

    A call that isn't settled is never counted as free: its maximum is in the upper bound.
    """
    chats = [d for d in reservations if d["operation"] == "chat"]
    known = sum(d.get("actual_cost") or 0 for d in chats if d["state"] == "SETTLED")
    open_ = [d for d in chats if d["state"] not in ("SETTLED", "RELEASED")]
    return {
        "cost_usd": known / 1_000_000,
        "unsettled_calls": len(open_),
        "cost_usd_max": (known + sum(d["max_cost"] for d in open_)) / 1_000_000,
    }


def report(
    case: str, prompt: str, n: int, out: RunOutput, r: Rig, s: float, texts: list[str]
) -> dict[str, Any]:
    """One attempt's record: outcome, every failing check, judgement, tokens, cost, draft."""
    chats = [a for a in r.recorder.attempts if a.operation is AiOperation.CHAT]
    # Shield and PII are stand-ins here: only the chat reservations cost anything.
    record: dict[str, Any] = {
        "case": case, "prompt": prompt, "run": n, "outcome": out.state.value,
        "code": out.code, "checks": [], "chat_calls": len(chats),
        "prompt_tokens": out.usage.prompt_tokens,
        "completion_tokens": out.usage.completion_tokens,
        "reasoning_tokens": out.usage.reasoning_tokens,
        **costs(r.reservations()), "seconds": round(s, 1),
        "expected": list(EXPECTED[case]), "judged": False,
    }  # fmt: skip
    if out.candidate is not None:
        record["draft"] = out.candidate.draft
        record["judged"] = out.candidate.draft["assessment"] in EXPECTED[case]
    elif out.refused is not None:
        record["checks"] = [f"{code}:{at or 'none'}" for code, at in out.refused.checks]
        record["draft"] = out.refused.draft
    elif out.failure_codes:
        record["checks"] = [f"{code}:none" for code in out.failure_codes]
    if out.candidate is None and texts:
        record["raw"] = texts[-1]  # synthetic cases only: the answer as the model sent it
    return record


async def attempt(
    case: str,
    prompt: str,
    n: int,
    client: httpx.AsyncClient,
    tokens: ScopedTokens,
    args: argparse.Namespace,
) -> dict[str, Any]:
    """One run on a fresh memory ledger, with only chat sent to Azure."""
    r = await rig(reads=CASES[case]())
    stand_ins = r.ports
    texts: list[str] = []

    def ports(gate: RunGate) -> AiPorts:
        chat = _Kept(AzureChat(MeteredTransport(client, tokens, gate), args.endpoint,
                               args.scope, args.deployment))  # fmt: skip
        chat.texts = texts
        return replace(stand_ins(gate), chat=chat)

    r.ports = ports  # type: ignore[method-assign]
    started = time.monotonic()
    out = await r.run(PROMPTS[prompt])
    return report(case, prompt, n, out, r, time.monotonic() - started, texts)


def parse_args(argv: list[str]) -> argparse.Namespace:
    """The loop's arguments, with the endpoint checked before any token is requested."""
    parser = argparse.ArgumentParser(prog="draft_loop", description=__doc__.split("\n")[0])
    parser.add_argument("--endpoint", required=True, help="the Azure OpenAI origin")
    parser.add_argument("--deployment", required=True, help="the chat deployment")
    parser.add_argument("--scope", default=COGNITIVE_SCOPE)
    parser.add_argument("--cases", default="all", help=f"all, or some of {','.join(CASES)}")
    parser.add_argument("--prompt", choices=("both", *PROMPTS), default="both")
    parser.add_argument("--runs", type=int, default=3, help="runs per case and prompt")
    # The default covers every case on both prompts three times; a smaller --max still holds.
    parser.add_argument("--max", type=int, default=42, help="attempts in all, at most")
    parser.add_argument("--out", type=Path, help="append each attempt as a JSON line here")
    args = parser.parse_args(argv)
    args.endpoint = _ai_origin(args.endpoint, "--endpoint")
    args.cases = list(CASES) if args.cases == "all" else args.cases.split(",")
    if unknown := [c for c in args.cases if c not in CASES]:
        parser.error(f"unknown cases: {','.join(unknown)}")
    args.prompts = list(PROMPTS) if args.prompt == "both" else [args.prompt]
    if args.runs < 1 or len(args.cases) * len(args.prompts) * args.runs > args.max:
        parser.error("--runs must be at least 1, and every attempt must fit in --max")
    return args


async def loop(
    args: argparse.Namespace,
    *,
    transport: httpx.AsyncBaseTransport | None = None,
    credential: AsyncTokenCredential | None = None,
) -> int:
    """Run every case and prompt ``--runs`` times, then print the pass count of each.

    Args:
        args (argparse.Namespace): From :func:`parse_args`.
        transport (httpx.AsyncBaseTransport | None): Tests only: in place of Azure.
        credential (AsyncTokenCredential | None): Tests only: in place of the Azure CLI.

    Returns:
        int: 0 if every attempt drafted, else 1.
    """
    client = httpx.AsyncClient(
        transport=transport or httpx.AsyncHTTPTransport(retries=0), timeout=60,
        follow_redirects=False, trust_env=False,
    )  # fmt: skip
    tokens = ScopedTokens(credential or AzureCliCredential())
    passed: Counter[tuple[str, str]] = Counter()
    judged = 0
    cost = cost_max = 0.0
    unsettled = 0
    try:
        for case in args.cases:
            for prompt in args.prompts:
                for n in range(1, args.runs + 1):
                    record = await attempt(case, prompt, n, client, tokens, args)
                    passed[case, prompt] += record["outcome"] == InvestigationState.DRAFTED.value
                    judged += record["judged"]
                    cost += record["cost_usd"]
                    cost_max += record["cost_usd_max"]
                    unsettled += record["unsettled_calls"]
                    print(json.dumps({k: v for k, v in record.items() if k != "draft"},
                                     separators=(",", ":")))  # fmt: skip
                    if "draft" in record:
                        print(json.dumps(record["draft"], sort_keys=True))
                    if args.out is not None:
                        with args.out.open("a", encoding="utf-8") as f:
                            f.write(json.dumps(record, sort_keys=True) + "\n")
    finally:
        await client.aclose()
        await tokens.close()
    for case in args.cases:
        for prompt in args.prompts:
            print(f"draft_loop case={case} prompt={prompt} "
                  f"passed={passed[case, prompt]}/{args.runs}")  # fmt: skip
    total = len(args.cases) * len(args.prompts) * args.runs
    print(f"draft_loop passed={sum(passed.values())}/{total} cost_usd={cost:.6f} "
          f"unsettled_calls={unsettled} cost_usd_max={cost_max:.6f}")  # fmt: skip
    # Judgement is reported, not gated: whether it blocks is the owner's call.
    print(f"draft_loop judged={judged}/{total}")
    return 0 if sum(passed.values()) == total else 1


def main(argv: list[str] | None = None) -> int:
    """Run the loop.

    Args:
        argv (list[str] | None): Arguments; defaults to the process arguments.

    Returns:
        int: The exit status.
    """
    return asyncio.run(loop(parse_args(sys.argv[1:] if argv is None else argv)))


if __name__ == "__main__":
    sys.exit(main())
