"""D1-A: what may reach a provider at all (design §6.3, ADR 0020).

Only the bound case's evidence, all synthetic or all published under a recorded open
licence, under one of the fixed prompts exactly as written, from the worker's runner. It
runs before any reservation, and again on the A5 lookup's result.
"""

from collections.abc import Iterable
from typing import Final

from spa.agent.ports import ELIGIBLE, RunBinding
from spa.agent.prompts import PROMPTS
from spa.app.ai import Instructions
from spa.domain.evidence import Evidence

NOT_ELIGIBLE: Final = "not_eligible"
WORKER: Final = "worker"
"""The one caller that may dispatch: the worker's runner."""


def dispatch_check(
    binding: RunBinding, evidence: Iterable[Evidence], prompt: Instructions, *, caller: str
) -> str | None:
    """Refuse unless everything about to be sent is eligible, of one class, and fixed.

    Args:
        binding (RunBinding): The run (its case was bound only if wholly eligible).
        evidence (Iterable[Evidence]): Every row the request will carry.
        prompt (Instructions): The prompt, which must be a fixed one, unchanged.
        caller (str): Who is dispatching.

    Returns:
        str | None: ``not_eligible``, or None when the request may go.
    """
    rows = list(evidence)
    fixed = PROMPTS.get(prompt.version)
    if (
        caller != WORKER
        or fixed is None
        or fixed.text != prompt.text
        or not rows
        or len({e.provenance for e in rows}) != 1
        or rows[0].provenance not in ELIGIBLE
        or any((e.tenant_id, e.case_id) != (binding.tenant_id, binding.case_id) for e in rows)
    ):
        return NOT_ELIGIBLE
    return None
