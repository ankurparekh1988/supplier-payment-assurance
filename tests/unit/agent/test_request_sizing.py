"""The exact A5 and smoke requests fit the 10K TPM deployment (design §11).

For the calls one run makes within a minute, counted units plus ``max_completion_tokens``
stay within 10,000. Counted bytes overstate tokens, so this is a sufficient check.
"""

import json

from spa.agent.prompts import A5, DIRECT
from spa.app.ai import AiOperation
from spa.app.prices import counted_units
from tests.unit.agent.rig import answer, calls, rig, tool_call
from tests.unit.agent.test_citations import GOOD

TPM = 10_000


async def test_a5_and_smoke_requests_fit_the_10k_tpm_check() -> None:
    sized = {}
    for prompt, script in ((A5, (calls(tool_call()), answer(GOOD))), (DIRECT, (answer(GOOD),))):
        r = await rig(*script)
        await r.run(prompt)
        chats = [a for a in r.recorder.attempts if a.operation is AiOperation.CHAT]
        assert len(chats) == len(script)
        sized[prompt.version] = [
            (counted_units(a), json.loads(a.body)["max_completion_tokens"]) for a in chats
        ]
    for version, attempts in sized.items():
        assert sum(units + cap for units, cap in attempts) <= TPM, (version, attempts)
