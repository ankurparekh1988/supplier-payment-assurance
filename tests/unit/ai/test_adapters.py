"""AC9: each real adapter's request and response contract, on synthetic fixtures.

R155 #1: trustworthy usage settles in full even when the output is refused.
R155 #3: reordered PII ids and shuffled embedding indexes succeed, matched by id/index.
"""

import json
import logging
import re
from typing import Any

import httpx
import pytest

from spa.adapters.metered import AzureChat, AzureEmbedder, AzurePii, AzureShield
from spa.app.ai import (
    ChatResult,
    Embeddings,
    PiiCategory,
    PiiSpan,
    Refusal,
    RefusalReason,
    ScreenedContext,
    ShieldResult,
    Stage,
    TextRecords,
    TokenUsage,
    ToolCall,
    Verdict,
    screen_untrusted,
)
from spa.testing.ai_fake import FakePii
from tests.unit.ai import fixtures
from tests.unit.ai.support import Harness, harness

COG = "https://synthetic.cognitiveservices.azure.com"
AOAI = "https://synthetic.openai.azure.com"
COG_SCOPE = "https://cognitiveservices.azure.com/.default"
TENANT = fixtures.TENANT


def returning(value: Any, status: int = 200) -> Any:
    raw = value if isinstance(value, bytes) else fixtures.body(value)
    return lambda request: httpx.Response(status, content=raw)


def sent(h: Harness) -> dict[str, Any]:
    [request] = h.requests
    result = json.loads(request.content)
    assert isinstance(result, dict)
    return result


def settled(h: Harness) -> Any:
    steps = [s for s in h.gate.journal if s[0] in {"settle", "unknown"}]
    assert len(steps) == 1
    return steps[0][2] if steps[0][0] == "settle" else "unknown"


# Prompt Shields


def shield(h: Harness) -> AzureShield:
    return AzureShield(h.transport, COG, COG_SCOPE)


async def test_shield_request_contract() -> None:
    h = harness(returning(fixtures.shield_body(False, [False, False])))
    result = await shield(h).screen("question", ["doc one", "x" * 1_500])
    assert result == ShieldResult(Verdict.CLEAN, (Verdict.CLEAN, Verdict.CLEAN))
    [request] = h.requests
    assert request.url.path == "/contentsafety/text:shieldPrompt"
    assert request.url.params["api-version"] == "2024-09-01"
    assert sent(h) == {"userPrompt": "question", "documents": ["doc one", "x" * 1_500]}
    # Text records per document and for the user prompt; no tokens.
    assert h.gate.attempts[0].text_records == 1 + 1 + 2
    assert settled(h) == TextRecords(4)


async def test_task_only_shield_call_sends_an_empty_document_list() -> None:
    h = harness(returning(fixtures.shield_body(False, [])))
    assert await shield(h).screen("", []) == ShieldResult(Verdict.CLEAN, ())
    assert sent(h) == {"userPrompt": "", "documents": []}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (fixtures.shield_body(True, [False]), ShieldResult(Verdict.ATTACK, (Verdict.CLEAN,))),
        (fixtures.shield_body(False, [True]), ShieldResult(Verdict.CLEAN, (Verdict.ATTACK,))),
        (fixtures.shield_body("false", [False]), ShieldResult(Verdict.UNCHECKED, (Verdict.CLEAN,))),
        (fixtures.shield_body(0, [False]), ShieldResult(Verdict.UNCHECKED, (Verdict.CLEAN,))),
        (fixtures.shield_body(False, [None]), ShieldResult(Verdict.CLEAN, (Verdict.UNCHECKED,))),
        (
            {"documentsAnalysis": [{"attackDetected": False}]},
            ShieldResult(Verdict.UNCHECKED, (Verdict.CLEAN,)),
        ),
        (fixtures.shield_body(False, []), ShieldResult(Verdict.UNCHECKED, (Verdict.UNCHECKED,))),
        (
            fixtures.shield_body(False, [False, False]),
            ShieldResult(Verdict.UNCHECKED, (Verdict.UNCHECKED,)),
        ),
    ],
)
async def test_shield_clean_needs_an_explicit_false(body: Any, expected: ShieldResult) -> None:
    h = harness(returning(body))
    assert await shield(h).screen("q", ["d"]) == expected
    assert settled(h) == TextRecords(2)


_NO_QUESTION = {"documentsAnalysis": [{"attackDetected": False}]}


@pytest.mark.parametrize(
    ("body", "expected"),
    [
        (_NO_QUESTION, ShieldResult(Verdict.CLEAN, (Verdict.CLEAN,))),
        (
            {"userPromptAnalysis": None} | _NO_QUESTION,
            ShieldResult(Verdict.CLEAN, (Verdict.CLEAN,)),
        ),
        # A verdict that is there but malformed is still doubt, empty question or not.
        (
            {"userPromptAnalysis": {}} | _NO_QUESTION,
            ShieldResult(Verdict.UNCHECKED, (Verdict.CLEAN,)),
        ),
        (fixtures.shield_body(True, [False]), ShieldResult(Verdict.ATTACK, (Verdict.CLEAN,))),
        # Every document still needs its own explicit false.
        ({"documentsAnalysis": [{}]}, ShieldResult(Verdict.CLEAN, (Verdict.UNCHECKED,))),
        ({}, ShieldResult(Verdict.UNCHECKED, (Verdict.UNCHECKED,))),
    ],
)
async def test_an_empty_question_needs_no_verdict_but_every_document_does(
    body: Any, expected: ShieldResult
) -> None:
    h = harness(returning(body))
    assert await shield(h).screen("", ["d"]) == expected
    assert settled(h) == TextRecords(2)


@pytest.mark.parametrize(
    ("question", "body", "expected"),
    [
        ("", {}, ShieldResult(Verdict.CLEAN, ())),
        ("", {"documentsAnalysis": None}, ShieldResult(Verdict.CLEAN, ())),
        ("q", fixtures.shield_body(False, []) | {"documentsAnalysis": None},
         ShieldResult(Verdict.CLEAN, ())),
        ("q", {}, ShieldResult(Verdict.UNCHECKED, ())),  # the question was submitted
        ("", {"documentsAnalysis": "x"}, ShieldResult(Verdict.UNCHECKED, ())),
    ],
)  # fmt: skip
async def test_with_no_documents_their_analysis_may_be_absent(
    question: str, body: Any, expected: ShieldResult
) -> None:
    # A published case submits neither a question nor a document: nothing needs a verdict.
    assert await shield(harness(returning(body))).screen(question, []) == expected


async def test_the_agent_screening_shape_passes_the_gate_without_a_question_verdict() -> None:
    # The agent screens one supplier name under an empty question (the first live A5 run).
    screened = await screen_untrusted(
        shield(harness(returning(_NO_QUESTION))), FakePii(), TENANT, "", ["Synthetic Ltd"]
    )
    assert isinstance(screened, ScreenedContext)
    asked = await screen_untrusted(
        shield(harness(returning(_NO_QUESTION))), FakePii(), TENANT, "q", ["Synthetic Ltd"]
    )
    assert asked == Refusal(RefusalReason.CHECK_UNAVAILABLE)  # a real question needs one


@pytest.mark.parametrize(
    ("body", "documents", "shape"),
    [
        (fixtures.shield_body(False, [False]), 1, "prompt:clean,documents:clean"),
        (_NO_QUESTION, 1, "prompt:absent,documents:clean"),
        (
            {
                "userPromptAnalysis": {"attackDetected": "no"},
                "documentsAnalysis": [{"attackDetected": None}, {"attackDetected": True}],
            },
            2,
            "prompt:malformed,documents:attack+malformed",
        ),  # fmt: skip
        ({"userPromptAnalysis": {"attackDetected": False}}, 1, "prompt:clean,documents:absent"),
        (fixtures.shield_body(False, [False, False]), 1, "prompt:clean,documents:count"),
        ({"documentsAnalysis": "x"}, 1, "prompt:absent,documents:malformed"),
        (fixtures.shield_body(False, []), 0, "prompt:clean,documents:none"),
    ],
)
async def test_the_call_log_names_the_shield_reply_shape_in_codes(
    caplog: pytest.LogCaptureFixture, body: Any, documents: int, shape: str
) -> None:
    # The reply body is never kept, so its shape is how a refused screening is explained.
    caplog.set_level(logging.INFO, logger="spa.ai")
    await shield(harness(returning(body))).screen("q", ["d"] * documents)
    [line] = [r.getMessage() for r in caplog.records if r.getMessage().startswith("ai.call ")]
    assert dict(re.findall(r"(\w+)=(\S+)", line))["shield"] == shape


async def test_unparseable_shield_body_is_refused_but_settled() -> None:
    h = harness(returning(b"<html>"))
    assert await shield(h).screen("q", ["d"]) == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)
    assert settled(h) == TextRecords(2)


def test_shield_refuses_calls_beyond_its_limits() -> None:
    h = harness(returning({}))
    with pytest.raises(ValueError):
        shield(h)._payload("q", ["d"] * 6)
    with pytest.raises(ValueError):
        shield(h)._payload("q", ["d" * 6_000, "d" * 6_000])


# PII


def pii(h: Harness) -> AzurePii:
    return AzurePii(h.transport, COG, COG_SCOPE)


async def test_pii_request_contract() -> None:
    h = harness(returning(fixtures.pii_body([("1", []), ("2", [])])))
    assert await pii(h).detect(TENANT, ["one", "two"]) == [[], []]
    [request] = h.requests
    assert request.url.path == "/language/:analyze-text"
    assert request.url.params["api-version"] == "2024-11-01"
    body = sent(h)
    assert body["kind"] == "PiiEntityRecognition"
    assert body["parameters"]["stringIndexType"] == "UnicodeCodePoint"
    assert body["parameters"]["loggingOptOut"] is True
    # The project's entity policy: people and UK identifiers in council payment evidence,
    # never the suppliers, dates and amounts that are the evidence.
    assert body["parameters"]["piiCategories"] == [
        "Person",
        "Email",
        "PhoneNumber",
        "Address",
        "InternationalBankingAccountNumber",
        "SWIFTCode",
        "CreditCardNumber",
        "UKNationalInsuranceNumber",
        "UKNationalHealthNumber",
        "UKUniqueTaxpayerNumber",
        "UKDriversLicenseNumber",
        "UKElectoralRollNumber",
        "USUKPassportNumber",
    ]
    assert body["analysisInput"]["documents"] == [
        {"id": "1", "language": "en", "text": "one"},
        {"id": "2", "language": "en", "text": "two"},
    ]
    assert settled(h) == TextRecords(2)


async def test_pii_reordered_ids_match_by_id_and_unknown_categories_become_other() -> None:
    body = fixtures.pii_body(
        [
            ("2", [fixtures.entity("SomeNewCategory", 0, 3)]),
            ("1", [fixtures.entity("Email", 4, 5), fixtures.entity("Person", 0, 3)]),
        ]
    )
    h = harness(returning(body))
    result = await pii(h).detect(TENANT, ["Ann a@b.c", "xyz"])
    assert result == [
        [PiiSpan(PiiCategory.EMAIL, 4, 5, 0.9), PiiSpan(PiiCategory.PERSON, 0, 3, 0.9)],
        [PiiSpan(PiiCategory.OTHER, 0, 3, 0.9)],
    ]
    assert "Ann" not in repr(result)


@pytest.mark.parametrize(
    "body",
    [
        fixtures.pii_body([("1", []), ("3", [])]),  # unknown id
        fixtures.pii_body([("1", []), ("1", [])]),  # duplicate
        fixtures.pii_body([("1", [])]),  # missing
        fixtures.pii_body([("1", [])], errors=["2"]),  # per-document error
        fixtures.pii_body([("1", [fixtures.entity("Email", -1, 2)]), ("2", [])]),
        fixtures.pii_body([("1", [fixtures.entity("Email", 0, 0)]), ("2", [])]),
        fixtures.pii_body([("1", [fixtures.entity("Email", 2, 5)]), ("2", [])]),  # past end
        fixtures.pii_body([("1", [fixtures.entity("Email", "0", 2)]), ("2", [])]),
        fixtures.pii_body([("1", [fixtures.entity("Email", True, 2)]), ("2", [])]),
        {"results": {"documents": "nope", "errors": []}},
    ],
)
async def test_pii_malformed_responses_are_rejected(body: Any) -> None:
    h = harness(returning(body))
    assert await pii(h).detect(TENANT, ["abcd", "efgh"]) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert settled(h) == TextRecords(2)


def test_pii_refuses_calls_beyond_its_limits() -> None:
    h = harness(returning({}))
    with pytest.raises(ValueError):
        pii(h)._payload(["t"] * 6)
    with pytest.raises(ValueError):
        pii(h)._payload(["t" * 5_121])


# Embeddings


def embedder(h: Harness) -> AzureEmbedder:
    return AzureEmbedder(h.transport, AOAI, COG_SCOPE, "synthetic-embeddings")


async def test_embedding_request_contract() -> None:
    h = harness(returning(fixtures.embedding_body(2)))
    result = await embedder(h).embed(["a", "b"])
    assert isinstance(result, Embeddings)
    assert result.usage == TokenUsage(10)
    [request] = h.requests
    assert request.url.path == "/openai/v1/embeddings"
    assert "api-version" not in request.url.params
    assert sent(h) == {
        "model": "synthetic-embeddings",
        "input": ["a", "b"],
        "dimensions": 1024,
        "encoding_format": "float",
    }
    assert settled(h) == TokenUsage(10)


async def test_shuffled_unique_indexes_map_by_index() -> None:
    h = harness(returning(fixtures.embedding_body(3, order=[2, 0, 1])))
    result = await embedder(h).embed(["a", "b", "c"])
    assert isinstance(result, Embeddings)
    assert [v[0] for v in result.vectors] == [0.0, 1.0, 2.0]


@pytest.mark.parametrize(
    "body",
    [
        fixtures.embedding_body(2, order=[0, 0]),
        fixtures.embedding_body(2, order=[0, 2]),
        fixtures.embedding_body(1),
        fixtures.embedding_body(3),
        fixtures.embedding_body(2, dims=3072),
        {**fixtures.embedding_body(2), "data": [{"index": True, "embedding": [0.0] * 1024}] * 2},
    ],
)
async def test_bad_embedding_responses_are_refused_but_settled(body: Any) -> None:
    h = harness(returning(body))
    assert await embedder(h).embed(["a", "b"]) == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)
    # The reported usage is settled whatever is wrong with the vectors.
    assert settled(h) == TokenUsage(body["usage"]["prompt_tokens"])


async def test_non_finite_embedding_values_are_refused() -> None:
    raw = fixtures.body(fixtures.embedding_body(1)).replace(b"0.0,", b"NaN,", 1)
    h = harness(returning(raw))
    assert await embedder(h).embed(["a"]) == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)
    assert settled(h) == TokenUsage(5)


@pytest.mark.parametrize(
    "usage", [None, {"prompt_tokens": -1, "total_tokens": 1}, {"prompt_tokens": "5"}]
)
async def test_embedding_usage_missing_or_invalid_is_unknown(usage: Any) -> None:
    body = fixtures.embedding_body(1)
    if usage is None:
        del body["usage"]
    else:
        body["usage"] = usage
    h = harness(returning(body))
    assert await embedder(h).embed(["a"]) == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)
    assert settled(h) == "unknown"


# Chat


def chat(h: Harness) -> AzureChat:
    return AzureChat(h.transport, AOAI, COG_SCOPE, "synthetic-chat")


async def test_chat_request_contract_keeps_instructions_apart() -> None:
    h = harness(returning(fixtures.chat_body()))
    context = await fixtures.screened_context()
    result = await chat(h).complete(fixtures.chat_request(context, limit=200))
    assert result == ChatResult("Synthetic answer.", (), TokenUsage(40, 12))
    [request] = h.requests
    assert request.url.path == "/openai/v1/chat/completions"
    assert "api-version" not in request.url.params
    assert sent(h) == {
        "model": "synthetic-chat",
        "messages": [
            {"role": "system", "content": fixtures.INSTRUCTIONS.text},
            {"role": "user", "content": context.render()},
        ],
        "max_completion_tokens": 200,
    }
    assert settled(h) == TokenUsage(40, 12)


async def test_tool_calls_are_accepted_only_when_tools_were_offered() -> None:
    calls = [{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
    body = fixtures.chat_body(content=None, finish="tool_calls", tool_calls=calls)
    tool = {"type": "function", "function": {"name": "lookup", "parameters": {}}}
    context = await fixtures.screened_context()
    h = harness(returning(body))
    result = await chat(h).complete(fixtures.chat_request(context, tools=(tool,)))
    assert result == ChatResult(None, (ToolCall("c1", "lookup", "{}"),), TokenUsage(40, 12))
    assert sent(h)["tools"] == [tool]
    h = harness(returning(body))
    assert await chat(h).complete(fixtures.chat_request(context)) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )


@pytest.mark.parametrize(
    ("body", "reason"),
    [
        (fixtures.chat_body(finish="length"), RefusalReason.MALFORMED),
        (fixtures.chat_body(finish="content_filter"), RefusalReason.CONTENT_FILTERED),
        (fixtures.chat_body(content=None, refusal="I can't help"), RefusalReason.CONTENT_FILTERED),
        (fixtures.chat_body(finish="weird"), RefusalReason.MALFORMED),
        (fixtures.chat_body(content=None), RefusalReason.MALFORMED),
        ({**fixtures.chat_body(), "choices": []}, RefusalReason.MALFORMED),
    ],
)
async def test_unusable_chat_results_are_refused_but_settled(
    body: Any, reason: RefusalReason
) -> None:
    h = harness(returning(body))
    context = await fixtures.screened_context()
    assert await chat(h).complete(fixtures.chat_request(context)) == Refusal(
        reason, Stage.AFTER_SENT
    )
    assert settled(h) == TokenUsage(40, 12)


async def test_usage_overrun_refuses_output_and_settles_in_full() -> None:
    usage = {"prompt_tokens": 40, "completion_tokens": 150, "total_tokens": 190}
    h = harness(returning(fixtures.chat_body(usage=usage)))
    context = await fixtures.screened_context()
    assert await chat(h).complete(fixtures.chat_request(context, limit=100)) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert settled(h) == TokenUsage(40, 150)  # never capped at the requested limit


@pytest.mark.parametrize(
    "usage",
    [
        {},
        {"prompt_tokens": 1},
        {"prompt_tokens": -1, "completion_tokens": 1},
        {"prompt_tokens": 1.5, "completion_tokens": 1},
        {"prompt_tokens": True, "completion_tokens": 1},
        {"prompt_tokens": 2**31, "completion_tokens": 1},
        "lots",
    ],
)
async def test_untrustworthy_chat_usage_is_unknown(usage: Any) -> None:
    h = harness(returning(fixtures.chat_body(usage=usage)))
    context = await fixtures.screened_context()
    assert await chat(h).complete(fixtures.chat_request(context)) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert settled(h) == "unknown"


async def test_an_extra_analysis_on_a_task_only_call_is_unchecked() -> None:
    h = harness(returning(fixtures.shield_body(False, [True])))
    assert await shield(h).screen("q", []) == ShieldResult(Verdict.UNCHECKED, ())


async def test_a_deeply_nested_safety_body_still_settles_its_records() -> None:
    h = harness(returning(b"[" * 200_000))
    assert await shield(h).screen("q", ["d"]) == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)
    assert settled(h) == TextRecords(2)


async def test_an_overflowing_embedding_value_is_refused_but_settled() -> None:
    raw = fixtures.body(fixtures.embedding_body(1)).replace(b"0.0,", b"1" + b"0" * 400 + b",", 1)
    h = harness(returning(raw))
    assert await embedder(h).embed(["a"]) == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)
    assert settled(h) == TokenUsage(5)


async def test_pii_counts_per_category_are_logged(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("INFO", logger="spa.ai")
    body = fixtures.pii_body(
        [("1", [fixtures.entity("Email", 0, 2), fixtures.entity("Person", 2, 2)])]
    )
    h = harness(returning(body))
    await pii(h).detect(TENANT, ["abcd"])
    assert any("pii=EMAIL:1,PERSON:1" in r.getMessage() for r in caplog.records)


@pytest.mark.parametrize(
    "message",
    [
        {"content": "Answer.", "tool_calls": {}},  # wrong type, not "absent"
        {"content": "Answer.", "tool_calls": []},
        {"content": 5, "tool_calls": None},
        {"content": "Answer.", "refusal": 7},
    ],
)
async def test_wrongly_typed_stop_fields_are_malformed_but_settled(message: dict[str, Any]) -> None:
    body = fixtures.chat_body()
    body["choices"][0]["message"] = {"role": "assistant", **message}
    h = harness(returning(body))
    context = await fixtures.screened_context()
    assert await chat(h).complete(fixtures.chat_request(context)) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert settled(h) == TokenUsage(40, 12)


async def test_numeric_content_beside_valid_tool_calls_is_malformed() -> None:
    calls = [{"id": "c1", "type": "function", "function": {"name": "lookup", "arguments": "{}"}}]
    body = fixtures.chat_body(content=None, finish="tool_calls", tool_calls=calls)
    body["choices"][0]["message"]["content"] = 42
    tool = {"type": "function", "function": {"name": "lookup", "parameters": {}}}
    context = await fixtures.screened_context()
    h = harness(returning(body))
    assert await chat(h).complete(fixtures.chat_request(context, tools=(tool,))) == Refusal(
        RefusalReason.MALFORMED, Stage.AFTER_SENT
    )
    assert settled(h) == TokenUsage(40, 12)
