"""Indexing stays inside the retrieval_index purpose's per-call maximum."""

import json

import pytest

from spa.app.ai import AiOperation, Attempt, TokenUsage
from spa.app.prices import PRICE_VERSION, actual_cost, max_cost
from spa.db.rules import embedding_input, pack_vector, unpack_vector
from spa.domain.rules import TOPICS, parse_document
from spa.rules import batches, corpus_files, parse_args, queries

LIMIT = 10_000
"""US$0.01, the proposed maximum per attempt, in micro-USD."""


def _texts() -> list[str]:
    docs = [parse_document(p.read_bytes()) for p in corpus_files()]
    clauses = [embedding_input(c.heading, c.text) for d in docs for c in d.clauses]
    return clauses + queries()


def _reserved(inputs: list[str]) -> int:
    body = json.dumps({"input": inputs}).encode()
    return max_cost(Attempt(AiOperation.EMBEDDINGS, body), PRICE_VERSION)


def test_the_whole_corpus_and_its_queries_fit_one_call_within_the_limit() -> None:
    texts = _texts()
    assert len(texts) == 139 + len(TOPICS) + 62  # clauses, topic queries, frozen questions
    assert batches(texts, LIMIT) == [list(range(len(texts)))]
    assert _reserved(texts) <= LIMIT


@pytest.mark.parametrize("limit", [1_000, 2_500, 5_000])
def test_every_call_reserves_at_most_the_limit_and_covers_every_text_in_order(limit: int) -> None:
    texts = _texts()
    calls = batches(texts, limit)
    assert [i for call in calls for i in call] == list(range(len(texts)))
    assert all(_reserved([texts[i] for i in call]) <= limit for call in calls)
    assert len(calls) > 1


def test_a_calls_reported_tokens_can_never_cost_more_than_it_reserved() -> None:
    # A token is at least one byte, so even one token per byte stays within the reservation.
    texts = _texts()
    for call in batches(texts, LIMIT):
        inputs = [texts[i] for i in call]
        worst = TokenUsage(prompt_tokens=sum(len(t.encode()) for t in inputs), completion_tokens=0)
        assert actual_cost(AiOperation.EMBEDDINGS, worst, PRICE_VERSION) <= _reserved(inputs)


def test_an_input_too_large_for_one_call_is_refused_before_any_call() -> None:
    with pytest.raises(ValueError, match="exceeds"):
        batches(["short", "x" * 100_000], LIMIT)


def test_the_queries_are_the_topics_then_every_frozen_question() -> None:
    found = queries()
    assert found[: len(TOPICS)] == list(TOPICS.values())
    assert len(found) == len(TOPICS) + 62


def test_index_needs_an_explicit_maximum() -> None:
    with pytest.raises(SystemExit):
        parse_args(["index"])
    assert str(parse_args(["index", "--max-usd", "0.01"]).max_usd) == "0.01"


def test_a_replayed_vector_round_trips_as_float32() -> None:
    vector = [0.5, -0.25, 1.0, 0.0] * 256
    assert unpack_vector(pack_vector(vector)) == vector
    with pytest.raises(ValueError, match="size"):
        unpack_vector(pack_vector(vector[:10]))
