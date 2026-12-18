"""Reservation amounts (D2, CR-3): UTF-8 bytes plus pinned overheads, always rounded up."""

import json
import math

import pytest

from spa.app.ai import AiOperation, Attempt, TextRecords, TokenUsage
from spa.app.prices import (
    MESSAGE_OVERHEAD,
    PRICE_VERSION,
    PRICES,
    TOOL_OVERHEAD,
    actual_cost,
    counted_units,
    max_cost,
    run_ceiling,
)


def chat(messages: list[dict[str, str]], tools: int = 0, cap: int = 100) -> Attempt:
    payload: dict[str, object] = {"messages": messages, "max_completion_tokens": cap}
    if tools:
        payload["tools"] = [
            {"type": "function", "function": {"name": f"t{i}"}} for i in range(tools)
        ]
    return Attempt(AiOperation.CHAT, json.dumps(payload, separators=(",", ":")).encode())


def test_chat_counts_utf8_bytes_plus_overheads() -> None:
    attempt = chat([{"role": "user", "content": "£é😀"}], tools=2)
    expected = len(attempt.body) + MESSAGE_OVERHEAD + 2 * TOOL_OVERHEAD
    assert counted_units(attempt) == expected
    price = PRICES[PRICE_VERSION]
    assert max_cost(attempt, PRICE_VERSION) == math.ceil(
        expected * price.chat_input + 100 * price.chat_output
    )


def test_embedding_counts_inputs() -> None:
    body = json.dumps({"input": ["ab", "£"], "dimensions": 1024}).encode()
    attempt = Attempt(AiOperation.EMBEDDINGS, body)
    assert counted_units(attempt) == 2 + 2
    assert max_cost(attempt, PRICE_VERSION) == 1  # 4 x 0.158, rounded up


def test_safety_calls_cost_no_money() -> None:
    attempt = Attempt(AiOperation.SHIELD, b"{}", text_records=3)
    assert max_cost(attempt, PRICE_VERSION) == 0
    assert actual_cost(AiOperation.PII, TextRecords(3), PRICE_VERSION) == 0


def test_actual_cost_rounds_up() -> None:
    usage = TokenUsage(prompt_tokens=1, completion_tokens=1)
    assert actual_cost(AiOperation.CHAT, usage, PRICE_VERSION) == 3  # 0.484 + 1.936


def test_price_versions_are_append_only() -> None:
    assert next(iter(PRICES)) == "v1"
    with pytest.raises(KeyError):
        max_cost(chat([]), "v0")


def test_run_ceiling() -> None:
    assert run_ceiling(PRICE_VERSION) == 40_656  # 60K x 0.484 + 6K x 1.936, about $0.041


def test_malformed_body_counts_conservatively() -> None:
    attempt = Attempt(AiOperation.CHAT, b"not json")
    with pytest.raises(ValueError, match="chat body"):
        counted_units(attempt)
