"""Reservation amounts (D2, CR-3): UTF-8 bytes plus pinned overheads, always rounded up."""

import json
import math
import re
from decimal import Decimal
from pathlib import Path

import pytest

from spa.app.ai import AiOperation, Attempt, TextRecords, TokenUsage
from spa.app.prices import (
    CHAT_MODELS,
    MESSAGE_OVERHEAD,
    PRICE_VERSION,
    PRICES,
    TOOL_OVERHEAD,
    Prices,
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
    assert actual_cost(AiOperation.CHAT, usage, PRICE_VERSION) == 6  # 0.75 + 4.50


def test_price_versions_are_append_only() -> None:
    assert list(PRICES) == ["v1", "v2"]
    # v1 stays exactly as published: reservations made at it settle at it.
    assert PRICES["v1"] == Prices(Decimal("0.484"), Decimal("1.936"), Decimal("0.158"))
    assert PRICES["v2"] == Prices(Decimal("0.75"), Decimal("4.50"), Decimal("0.158"))
    with pytest.raises(KeyError):
        max_cost(chat([]), "v0")


def test_new_months_open_at_the_approved_chat_model() -> None:
    assert PRICE_VERSION == "v2"
    assert CHAT_MODELS == {
        "v1": ("gpt-4.1-mini", "2025-04-14", "Standard"),
        "v2": ("gpt-5.4-mini", "2026-03-17", "GlobalStandard"),
    }
    assert CHAT_MODELS.keys() == PRICES.keys()


def test_the_deployed_chat_model_is_the_priced_one() -> None:
    tf = (Path(__file__).parents[3] / "infra/stacks/platform/ai.tf").read_text(encoding="utf-8")
    pinned = re.search(r"chat_model\s*=\s*\{([^}]*)\}", tf)
    assert pinned is not None
    fields = dict(re.findall(r'(\w+)\s*=\s*"([^"]*)"', pinned.group(1)))
    assert (fields["name"], fields["version"], fields["sku"]) == CHAT_MODELS[PRICE_VERSION]


def test_each_version_settles_at_its_own_rates() -> None:
    usage = TokenUsage(prompt_tokens=1_000_000, completion_tokens=1_000_000)
    assert actual_cost(AiOperation.CHAT, usage, "v1") == 2_420_000  # $0.484 + $1.936
    assert actual_cost(AiOperation.CHAT, usage, "v2") == 5_250_000  # $0.75 + $4.50
    embedding = TokenUsage(prompt_tokens=1_000_000)
    assert actual_cost(AiOperation.EMBEDDINGS, embedding, "v1") == 158_000
    assert actual_cost(AiOperation.EMBEDDINGS, embedding, "v2") == 158_000


def test_run_ceiling() -> None:
    assert run_ceiling("v1") == 40_656  # 60K x 0.484 + 6K x 1.936, about $0.041
    assert run_ceiling(PRICE_VERSION) == 72_000  # 60K x 0.75 + 6K x 4.50


def test_malformed_body_counts_conservatively() -> None:
    attempt = Attempt(AiOperation.CHAT, b"not json")
    with pytest.raises(ValueError, match="chat body"):
        counted_units(attempt)
