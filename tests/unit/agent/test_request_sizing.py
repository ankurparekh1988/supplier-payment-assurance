"""The exact A5 and smoke requests fit the 10K TPM deployment (design §11).

For the calls one run makes within a minute, counted units plus ``max_completion_tokens``
stay within 10,000. Counted bytes overstate tokens, so this is a sufficient check. The
bodies are serialized by the real adapter, so the pinned reasoning effort and the caps
are counted exactly as they would be sent.
"""

import json
from datetime import date, timedelta
from uuid import UUID

from spa.agent.prompts import A5, DIRECT
from spa.agent.runner import DRAFT_CAP, LOOKUP_CAP
from spa.app.ai import AiOperation
from spa.app.prices import PRICE_VERSION, REASONING_EFFORT, counted_units
from tests.unit.agent.example import P_A, P_B
from tests.unit.agent.memory import MemoryReads, case_row, flag_row, member_row
from tests.unit.agent.rig import answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD

TPM = 10_000
# The synthetic source's longest supplier name format ("Synthetic Boundary YYYY-MM nnn
# Ltd", 34 characters); quotes stand in for its digits so JSON escaping is counted too.
LONGEST = 'Synthetic Boundary "2026"-"12" "9" Ltd'
# A planted synthetic case: 2 members and 1 flag. A larger case doesn't fit 10K at any
# lookup cap (6 members and 3 flags need about 7,000 units for the draft alone), so a
# hosted case's own shape is checked against this before the month is enabled.
MEMBERS, FLAGS = 2, 1


async def _sized(
    prompt: object, script: tuple[dict[str, object], ...], reads: MemoryReads | None = None
) -> list[tuple[int, int, dict[str, object]]]:
    r = await rig(*script, reads=reads)
    await r.run(prompt)  # type: ignore[arg-type]
    chats = [a for a in r.recorder.attempts if a.operation is AiOperation.CHAT]
    assert len(chats) == len(script)
    return [
        (counted_units(a), json.loads(a.body)["max_completion_tokens"], json.loads(a.body))
        for a in chats
    ]


async def test_a5_and_smoke_requests_fit_the_10k_tpm_check() -> None:
    effort = REASONING_EFFORT[PRICE_VERSION]
    a5 = await _sized(A5, (calls(tool_call()), answer(GOOD)))
    direct = await _sized(DIRECT, (answer(GOOD),))
    assert [cap for _, cap, _ in a5] == [LOOKUP_CAP, DRAFT_CAP]
    assert [cap for _, cap, _ in direct] == [DRAFT_CAP]
    for version, attempts in (("a5", a5), ("direct", direct)):
        assert all(body["reasoning_effort"] == effort for _, _, body in attempts)
        assert sum(units + cap for units, cap, _ in attempts) <= TPM, (version, attempts)


def _planted() -> MemoryReads:
    payments = [P_A, P_B, *(UUID(int=100 + i) for i in range(MEMBERS - 2))]
    members = [
        member_row(
            p, 100 + i, supplier_name=f"{LONGEST[:-4]}{i}Ltd",
            payment_date=date(2026, 11, 3) + timedelta(days=i),
        )
        for i, p in enumerate(payments)
    ]  # fmt: skip
    flags = [
        flag_row(pair_key=f"{i:02d}" * 32, earlier_payment_id=payments[i],
                 later_payment_id=payments[i + 1])
        for i in range(FLAGS)
    ]  # fmt: skip
    rows = {
        "get_case": [case_row(n=MEMBERS)],
        "case_members": members,
        "member_detail": members,
        "list_case_flags": flags,
    }
    return MemoryReads(rows=rows)


async def test_a5_fits_a_planted_case_with_the_longest_synthetic_names() -> None:
    a5 = await _sized(A5, (calls(tool_call()), answer(GOOD)), _planted())
    total = sum(units + cap for units, cap, _ in a5)
    assert total <= TPM, a5
