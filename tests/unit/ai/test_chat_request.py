"""``ChatRequest``'s typed facts and tool controls, and reasoning tokens in usage (§6.1)."""

import json
from typing import Any

import httpx
import pytest

from spa.adapters.metered import AzureChat
from spa.app.ai import ChatRequest, ChatResult, TokenUsage
from spa.domain.facts import TypedFacts
from tests.unit.ai import fixtures
from tests.unit.ai.support import harness

AOAI = "https://synthetic.openai.azure.com"
SCOPE = "https://cognitiveservices.azure.com/.default"
FACTS = TypedFacts({"case": {"ref": "c1", "n": 2}})
TOOL = {"type": "function", "function": {"name": "member_detail", "parameters": {}}}


async def _sent(request: ChatRequest, body: Any = None) -> tuple[dict[str, Any], object]:
    h = harness(lambda _: httpx.Response(200, content=fixtures.body(body or fixtures.chat_body())))
    result = await AzureChat(h.transport, AOAI, SCOPE, "synthetic-chat").complete(request)
    [sent] = h.requests
    payload = json.loads(sent.content)
    assert isinstance(payload, dict)
    return payload, result


async def test_chat_request_type_checks_facts_and_serializes_tool_choice_only_with_tools() -> None:
    context = await fixtures.screened_context()
    with pytest.raises(TypeError):
        fixtures.chat_request(context, facts={"case": {"ref": "c1"}})
    payload, _ = await _sent(fixtures.chat_request(context, facts=FACTS))
    # The facts come first in the user message, before the screened blocks.
    user = payload["messages"][1]["content"]
    assert user == f"<facts>{json.dumps(FACTS.as_json(), separators=(',', ':'))}</facts>\n" + (
        context.render()
    )
    # Without tools, neither control is sent even when set.
    payload, _ = await _sent(
        fixtures.chat_request(context, tool_choice="member_detail", parallel_tool_calls=False)
    )
    assert "tool_choice" not in payload and "parallel_tool_calls" not in payload
    calls = [{"id": "c", "type": "function", "function": {"name": "member_detail",
                                                          "arguments": "{}"}}]  # fmt: skip
    body = fixtures.chat_body(content=None, finish="tool_calls", tool_calls=calls)
    payload, _ = await _sent(
        fixtures.chat_request(
            context, tools=(TOOL,), tool_choice="member_detail", parallel_tool_calls=False
        ),
        body,
    )
    assert payload["tool_choice"] == {"type": "function", "function": {"name": "member_detail"}}
    assert payload["parallel_tool_calls"] is False


async def test_reasoning_tokens_are_recorded_within_completion() -> None:
    context = await fixtures.screened_context()
    usage = {
        "prompt_tokens": 40,
        "completion_tokens": 12,
        "completion_tokens_details": {"reasoning_tokens": 5},
    }
    _, result = await _sent(fixtures.chat_request(context), fixtures.chat_body(usage=usage))
    assert result == ChatResult("Synthetic answer.", (), TokenUsage(40, 12, reasoning_tokens=5))
    # Absent details leave it unknown; reasoning is never priced on its own.
    _, result = await _sent(fixtures.chat_request(context))
    assert isinstance(result, ChatResult) and result.usage.reasoning_tokens is None
