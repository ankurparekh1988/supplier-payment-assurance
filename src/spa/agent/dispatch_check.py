"""D1-A: what may reach a provider at all (design §6.3).

Only synthetic evidence, under one of the fixed prompts exactly as written, from the
worker's runner. It runs before any reservation, and again on the A5 lookup's result.
"""

from collections.abc import Iterable
from typing import Final

from spa.agent.ports import SYNTHETIC, RunBinding
from spa.agent.prompts import PROMPTS
from spa.app.ai import Instructions
from spa.domain.evidence import Evidence

NOT_SYNTHETIC: Final = "not_synthetic"
WORKER: Final = "worker"
"""The one caller that may dispatch: the worker's runner."""


def dispatch_check(
    binding: RunBinding, evidence: Iterable[Evidence], prompt: Instructions, *, caller: str
) -> str | None:
    """Refuse unless everything about to be sent is synthetic and fixed.

    Args:
        binding (RunBinding): The run (its case was bound only if wholly synthetic).
        evidence (Iterable[Evidence]): Every row the request will carry.
        prompt (Instructions): The prompt, which must be a fixed one, unchanged.
        caller (str): Who is dispatching.

    Returns:
        str | None: ``not_synthetic``, or None when the request may go.
    """
    rows = list(evidence)
    fixed = PROMPTS.get(prompt.version)
    if (
        caller != WORKER
        or fixed is None
        or fixed.text != prompt.text
        or not rows
        or any(e.provenance != SYNTHETIC for e in rows)
        or any((e.tenant_id, e.case_id) != (binding.tenant_id, binding.case_id) for e in rows)
    ):
        return NOT_SYNTHETIC
    return None
