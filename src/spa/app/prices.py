"""Reservation amounts and actual costs, in micro-USD (contract 11, D2/CR-3).

Input is counted as UTF-8 bytes of exactly what is sent, plus pinned per-message and
per-tool overheads: a conservative estimator, not a proven bound, until the first
authorized calls calibrate the overheads (A5). The overrun rule is the backstop.
Price versions are append-only: a reservation is always priced with its own version.
"""

import json
from dataclasses import dataclass
from decimal import Decimal
from typing import Any, Final

from spa.app.ai import AiOperation, Attempt, TextRecords, TokenUsage, Usage
from spa.domain.ledger import to_micro

MESSAGE_OVERHEAD: Final = 16
"""Units added per chat message for the provider's own framing tokens."""
TOOL_OVERHEAD: Final = 16
"""Units added per tool definition."""
RUN_INPUT_UNITS: Final = 60_000
"""C4: counted input per run."""
RUN_OUTPUT_TOKENS: Final = 6_000
"""C4: output tokens per run."""


@dataclass(frozen=True)
class Prices:
    """Micro-USD per unit (cost register row 1 and 2)."""

    chat_input: Decimal
    chat_output: Decimal
    embedding: Decimal


PRICES: Final[dict[str, Prices]] = {
    # gpt-4.1-mini regional: $0.484 / $1.936 per 1M; text-embedding-3-large: $0.158 per 1M.
    "v1": Prices(Decimal("0.484"), Decimal("1.936"), Decimal("0.158")),
    # gpt-5.4-mini Global Standard: $0.75 / $4.50 per 1M; the same regional embeddings.
    # Standard rates only: priority processing is never requested.
    "v2": Prices(Decimal("0.75"), Decimal("4.50"), Decimal("0.158")),
}
"""Append-only. Never edit a published version; add the next one."""
CHAT_MODELS: Final[dict[str, tuple[str, str, str]]] = {
    "v1": ("gpt-4.1-mini", "2025-04-14", "Standard"),
    "v2": ("gpt-5.4-mini", "2026-03-17", "GlobalStandard"),
}
"""The chat model, version and deployment SKU each price version was priced for."""


def chat_identity(version: str) -> str:
    """The model identity a response priced at ``version`` must report: model-version.

    Args:
        version (str): A price version.

    Returns:
        str: For example ``gpt-5.4-mini-2026-03-17``.

    Raises:
        KeyError: For an unknown price version.
    """
    model, release, _ = CHAT_MODELS[version]
    return f"{model}-{release}"


REASONING_EFFORT: Final[dict[str, str]] = {"v2": "none"}
"""The reasoning effort pinned per price version's chat model. Reasoning tokens count inside
the output cap: at ``low`` a live draft spent its whole 1,000-token cap reasoning and was cut
off. gpt-5.4-mini 2026-03-17 accepts ``none`` on the v1 chat API in live calls, so each cap
holds only the answer. Pricing is unchanged: reservations never read the effort."""


PRICE_VERSION: Final = "v2"
"""The version new months are opened with: the deployed chat model's (infra/stacks/platform)."""


def _body(attempt: Attempt) -> dict[str, Any]:
    try:
        body = json.loads(attempt.body)
    except ValueError:
        raise ValueError(f"unreadable {attempt.operation.value} body") from None
    if not isinstance(body, dict):
        raise ValueError(f"unreadable {attempt.operation.value} body")
    return body


def counted_units(attempt: Attempt) -> int:
    """The counted input of an attempt (0 for safety calls, which bill records).

    Args:
        attempt (Attempt): The exact bounded request.

    Returns:
        int: Chat: body bytes plus overheads. Embeddings: input bytes.

    Raises:
        ValueError: If a chat or embedding body can't be read.
    """
    if attempt.operation is AiOperation.CHAT:
        body = _body(attempt)
        messages, tools = body.get("messages", []), body.get("tools", [])
        if not isinstance(messages, list) or not isinstance(tools, list):
            raise ValueError("unreadable chat body")
        return len(attempt.body) + MESSAGE_OVERHEAD * len(messages) + TOOL_OVERHEAD * len(tools)
    if attempt.operation is AiOperation.EMBEDDINGS:
        inputs = _body(attempt).get("input")
        if not isinstance(inputs, list) or not all(isinstance(t, str) for t in inputs):
            raise ValueError("unreadable embeddings body")
        return sum(len(text.encode()) for text in inputs)
    return 0


def max_cost(attempt: Attempt, version: str) -> int:
    """The reservation amount: the estimated maximum, rounded up.

    Args:
        attempt (Attempt): The exact bounded request.
        version (str): The month's price version.

    Returns:
        int: Micro-USD.

    Raises:
        KeyError: For an unknown price version.
        ValueError: If the body can't be read.
    """
    prices = PRICES[version]
    if attempt.operation is AiOperation.CHAT:
        cap = _body(attempt).get("max_completion_tokens")
        if not isinstance(cap, int) or isinstance(cap, bool) or cap < 0:
            raise ValueError("unreadable chat body")
        return to_micro(counted_units(attempt) * prices.chat_input + cap * prices.chat_output)
    if attempt.operation is AiOperation.EMBEDDINGS:
        return to_micro(counted_units(attempt) * prices.embedding)
    return 0


def actual_cost(operation: AiOperation, usage: Usage, version: str) -> int:
    """What the provider's reported usage costs, rounded up.

    Args:
        operation (AiOperation): The operation.
        usage (Usage): Provider-reported usage.
        version (str): The reservation's own price version.

    Returns:
        int: Micro-USD; 0 for text records (F0).
    """
    prices = PRICES[version]
    if isinstance(usage, TextRecords):
        return 0
    if not isinstance(usage, TokenUsage):
        raise TypeError("unknown usage kind")
    if operation is AiOperation.CHAT:
        return to_micro(
            usage.prompt_tokens * prices.chat_input + usage.completion_tokens * prices.chat_output
        )
    return to_micro(usage.prompt_tokens * prices.embedding)


def run_ceiling(version: str) -> int:
    """C4's per-run money ceiling at ``version``: the devrun budget."""
    prices = PRICES[version]
    return to_micro(RUN_INPUT_UNITS * prices.chat_input + RUN_OUTPUT_TOKENS * prices.chat_output)
