"""Synthetic AI fixtures: hand-written response shapes, not a provider recording.

Every body here was written from the published REST contracts to exercise the adapters'
validation. None was captured from a real service; real shapes are proven only at the
first authorized call.
"""

import json
from typing import Any
from uuid import UUID

from spa.app.ai import ChatRequest, Instructions, ScreenedContext, screen_untrusted
from spa.testing.ai_fake import FakePii, FakeShield

TENANT = UUID(int=7)
INSTRUCTIONS = Instructions("synthetic-v1", "Answer from the evidence only.")


async def screened_context(task: str = "Why was this paid twice?") -> ScreenedContext:
    """Build a context the only legal way: through the gate, on the fakes."""
    context = await screen_untrusted(FakeShield(), FakePii(), TENANT, task, ["Synthetic note."])
    assert isinstance(context, ScreenedContext)
    return context


def chat_request(context: ScreenedContext, **kwargs: Any) -> ChatRequest:
    return ChatRequest(
        INSTRUCTIONS, context, max_completion_tokens=kwargs.pop("limit", 100), **kwargs
    )


def body(value: Any) -> bytes:
    return json.dumps(value).encode()


def chat_body(
    *,
    content: str | None = "Synthetic answer.",
    finish: str = "stop",
    usage: Any = None,
    tool_calls: Any = None,
    refusal: str | None = None,
) -> dict[str, Any]:
    message: dict[str, Any] = {"role": "assistant", "content": content, "refusal": refusal}
    if tool_calls is not None:
        message["tool_calls"] = tool_calls
    return {
        "id": "chatcmpl-synthetic",
        "model": "gpt-5.4-mini-2026-03-17",  # the pinned identity (prices.CHAT_MODELS v2)
        "choices": [{"index": 0, "finish_reason": finish, "message": message}],
        "usage": {"prompt_tokens": 40, "completion_tokens": 12, "total_tokens": 52}
        if usage is None
        else usage,
    }


def embedding_body(
    count: int, *, dims: int = 1024, order: list[int] | None = None
) -> dict[str, Any]:
    indexes = order if order is not None else list(range(count))
    return {
        "object": "list",
        "data": [
            {"object": "embedding", "index": i, "embedding": [float(i)] * dims} for i in indexes
        ],
        "usage": {"prompt_tokens": 5 * count, "total_tokens": 5 * count},
    }


def shield_body(prompt: Any = False, documents: list[Any] | None = None) -> dict[str, Any]:
    return {
        "userPromptAnalysis": {"attackDetected": prompt},
        "documentsAnalysis": [{"attackDetected": d} for d in (documents or [])],
    }


def pii_body(
    documents: list[tuple[str, list[dict[str, Any]]]], errors: list[str] | None = None
) -> dict[str, Any]:
    return {
        "kind": "PiiEntityRecognitionResults",
        "results": {
            "documents": [
                {"id": doc_id, "redactedText": "***", "entities": entities, "warnings": []}
                for doc_id, entities in documents
            ],
            "errors": [
                {"id": doc_id, "error": {"code": "InvalidArgument", "message": "synthetic"}}
                for doc_id in errors or []
            ],
            "modelVersion": "synthetic",
        },
    }


def entity(category: str, offset: Any, length: Any, text: str = "x") -> dict[str, Any]:
    return {
        "text": text,
        "category": category,
        "offset": offset,
        "length": length,
        "confidenceScore": 0.9,
    }
