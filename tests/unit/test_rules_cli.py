"""Indexing: a fixed plan of bounded calls, each response within the reader's limit."""

import hashlib
import json
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import httpx
import pytest

from spa.adapters.metered import MAX_RESPONSE_BYTES, AzureEmbedder
from spa.app.ai import AiOperation, Attempt, Embeddings, Refusal, RefusalReason, Stage, TokenUsage
from spa.app.prices import PRICE_VERSION, actual_cost, max_cost
from spa.db.rules import (
    EMBEDDING_MODEL,
    REPLAY_FORMAT,
    Pending,
    embedding_input,
    pack_vector,
    unpack_vector,
)
from spa.domain.rules import TOPICS, parse_document
from spa.rules import INPUTS_PER_CALL, PlanError, corpus_files, index, parse_args, plan, queries
from tests.unit.ai.support import harness

LIMIT = 10_000
"""US$0.01 in micro-USD: the whole index run's cap, and the purpose's per-attempt ceiling."""
FROZEN = (1737, 2156, 2349, 1940, 710, 308, 136)
"""Each call's rounded reservation for the committed corpus and queries, in micro-USD."""
REPLAY = Path(__file__).resolve().parents[1] / "fixtures" / "retrieval" / "rule-embeddings.json"
REPLAY_SHA256 = "b83852791f5710e357adac6f6d9846a88cc39679ea50a70a15676cabf282cb26"
"""The export of the live index, kept byte for byte: CI replays the benchmark from it."""


def _texts() -> list[str]:
    # The database's order: rulebook key, version, then clause order; then the queries.
    docs = sorted((parse_document(p.read_bytes()) for p in corpus_files()),
                  key=lambda d: (d.document_key, d.version))  # fmt: skip
    clauses = [embedding_input(c.heading, c.text) for d in docs for c in d.clauses]
    return clauses + queries()


def _reserved(inputs: list[str]) -> int:
    body = json.dumps({"input": inputs}).encode()
    return max_cost(Attempt(AiOperation.EMBEDDINGS, body), PRICE_VERSION)


def test_the_frozen_load_is_seven_calls_with_exact_reservations_within_the_cap() -> None:
    texts = _texts()
    assert len(texts) == 139 + len(TOPICS) + 62  # clauses, topic queries, frozen questions
    found = plan(texts, LIMIT)
    assert [len(c) for c in found.calls] == [32] * 6 + [15]
    assert found.reserved == FROZEN and found.total == 9_336 <= LIMIT
    assert [i for call in found.calls for i in call] == list(range(len(texts)))  # in order
    assert all(
        r == _reserved([texts[i] for i in c])
        for c, r in zip(found.calls, found.reserved, strict=True)
    )


def test_a_plan_over_the_cap_is_refused_before_any_call() -> None:
    with pytest.raises(PlanError, match="9336"):
        plan(_texts(), 9_335)
    assert plan([], LIMIT).calls == ()


def test_a_calls_reported_tokens_can_never_cost_more_than_it_reserved() -> None:
    # A token is at least one byte, so even one token per byte stays within the reservation.
    texts = _texts()
    for call in plan(texts, LIMIT).calls:
        inputs = [texts[i] for i in call]
        worst = TokenUsage(prompt_tokens=sum(len(t.encode()) for t in inputs), completion_tokens=0)
        assert actual_cost(AiOperation.EMBEDDINGS, worst, PRICE_VERSION) <= _reserved(inputs)


def _response(count: int) -> bytes:
    # A long but valid serialization: 24 characters a number, as a float's longest repr.
    number = "-1.2345678901234567e-05"
    vector = "[" + ", ".join([number] * 1024) + "]"
    data = ", ".join(
        f'{{"object": "embedding", "index": {i}, "embedding": {vector}}}' for i in range(count)
    )
    usage = f'{{"prompt_tokens": {count}, "total_tokens": {count}}}'
    return f'{{"object": "list", "data": [{data}], "usage": {usage}}}'.encode()


async def _embed(count: int) -> Embeddings | Refusal:
    h = harness(lambda request: httpx.Response(200, content=_response(count)))
    embedder = AzureEmbedder(h.transport, "https://synthetic.openai.azure.com",
                             "https://cognitiveservices.azure.com/.default", "embed")  # fmt: skip
    return await embedder.embed(["text"] * count)


async def test_a_full_call_s_response_passes_the_reader_and_the_one_call_plan_would_not() -> None:
    assert len(_response(INPUTS_PER_CALL)) < MAX_RESPONSE_BYTES
    found = await _embed(INPUTS_PER_CALL)
    assert isinstance(found, Embeddings) and len(found.vectors) == INPUTS_PER_CALL
    # All 207 texts in one call: a valid response the reader refuses after the send.
    assert len(_response(207)) > MAX_RESPONSE_BYTES
    assert await _embed(207) == Refusal(RefusalReason.MALFORMED, Stage.AFTER_SENT)


class _Store:
    def __init__(self) -> None:
        self.stored: list[list[str]] = []

    @asynccontextmanager
    async def begin(self) -> AsyncIterator[Any]:
        yield self


async def test_the_run_stores_each_call_in_order_and_stops_at_the_first_refusal(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    store = _Store()

    async def keep(connection: Any, chosen: Sequence[Pending], vectors: Any) -> None:
        connection.stored.append([p.text for p in chosen])

    monkeypatch.setattr("spa.rules.store_embeddings", keep)
    pending = [Pending(None, None, None, f"q{i}", f"{i:064x}") for i in range(80)]
    sent: list[list[str]] = []

    async def embed(texts: Sequence[str]) -> Embeddings | Refusal:
        sent.append(list(texts))
        if len(sent) == 3:
            return Refusal(RefusalReason.CHECK_UNAVAILABLE)
        return Embeddings(tuple((1.0,) * 1024 for _ in texts), TokenUsage(len(texts), 0))

    planned = plan([p.text for p in pending], LIMIT)
    waits: list[float] = []

    async def pause(seconds: float) -> None:
        waits.append(seconds)

    done = await index(store.begin, embed, pending, planned, pause_s=60, sleep=pause)
    assert done == {"calls": 3, "stored": 64, "refused": "CHECK_UNAVAILABLE"}
    assert waits == [60, 60]  # between calls only: none before the first or after the refusal
    assert [len(c) for c in sent] == [32, 32, 16]  # nothing after the refusal
    assert store.stored == [[f"q{i}" for i in range(32)], [f"q{i}" for i in range(32, 64)]]


def test_the_queries_are_the_topics_then_every_frozen_question() -> None:
    found = queries()
    assert found[: len(TOPICS)] == list(TOPICS.values())
    assert len(found) == len(TOPICS) + 62


async def test_calls_are_spaced_by_the_pause_and_none_follows_the_last(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The embeddings deployment allows 10,000 tokens a minute; one call is at most ~3,700.
    async def keep(connection: Any, chosen: Sequence[Pending], vectors: Any) -> None:
        return None

    monkeypatch.setattr("spa.rules.store_embeddings", keep)
    pending = [Pending(None, None, None, f"q{i}", f"{i:064x}") for i in range(207)]
    order: list[str] = []

    async def embed(texts: Sequence[str]) -> Embeddings | Refusal:
        order.append("call")
        return Embeddings(tuple((1.0,) * 1024 for _ in texts), TokenUsage(len(texts), 0))

    async def pause(seconds: float) -> None:
        order.append(f"wait {seconds:g}")

    planned = plan([p.text for p in pending], LIMIT)
    done = await index(_Store().begin, embed, pending, planned, pause_s=60, sleep=pause)
    assert done == {"calls": 7, "stored": 207, "refused": None}
    assert order == ["call"] + ["wait 60", "call"] * 6
    order.clear()
    await index(_Store().begin, embed, pending, planned, pause_s=0, sleep=pause)
    assert order == ["call"] * 7  # a zero pause sends back to back, with no wait at all


def test_the_command_line_maximum_admits_the_reviewed_plan() -> None:
    limit = parse_args(["index", "--max-usd", "0.01"]).max_usd
    assert plan(_texts(), limit).total == 9_336
    with pytest.raises(PlanError):
        plan(_texts(), parse_args(["index", "--max-usd", "0.009335"]).max_usd)


def test_index_needs_an_explicit_maximum() -> None:
    with pytest.raises(SystemExit):
        parse_args(["index"])
    # Dollars on the command line, micro-dollars in the plan: 0.01 is 10,000, not 1.
    assert parse_args(["index", "--max-usd", "0.01"]).max_usd == 10_000
    for bad in ("-0.01", "0.0000001", "ten"):
        with pytest.raises(SystemExit):
            parse_args(["index", "--max-usd", bad])
    assert parse_args(["index", "--max-usd", "0.01", "--dry-run"]).dry_run is True
    assert parse_args(["index", "--max-usd", "0.01"]).pause_s == 60
    assert parse_args(["index", "--max-usd", "0.01", "--pause-s", "90"]).pause_s == 90
    with pytest.raises(SystemExit):
        parse_args(["index", "--max-usd", "0.01", "--pause-s", "-1"])


def test_a_replayed_vector_round_trips_as_float32() -> None:
    vector = [0.5, -0.25, 1.0, 0.0] * 256
    assert unpack_vector(pack_vector(vector)) == vector
    with pytest.raises(ValueError, match="size"):
        unpack_vector(pack_vector(vector[:10]))


def test_the_recorded_replay_is_the_live_export_of_the_committed_corpus() -> None:
    raw = REPLAY.read_bytes()
    assert hashlib.sha256(raw).hexdigest() == REPLAY_SHA256
    replay = json.loads(raw)
    assert (replay["format"], replay["model"]) == (REPLAY_FORMAT, EMBEDDING_MODEL)
    docs = [parse_document(p.read_bytes()) for p in corpus_files()]
    clauses = {(d.document_key, d.version, c.clause_id): c.text_sha256
               for d in docs for c in d.clauses}  # fmt: skip
    found = {(c["rulebook_key"], c["version"], c["clause_id"]): c["text_sha256"]
             for c in replay["clauses"]}  # fmt: skip
    assert found == clauses and len(replay["clauses"]) == len(clauses) == 139
    assert sorted(q["query"] for q in replay["queries"]) == sorted(queries())
    rows = [*replay["clauses"], *replay["queries"]]
    assert {len(unpack_vector(r["embedding"])) for r in rows} == {1024}


def test_the_recorded_replay_holds_no_clause_text() -> None:
    raw = REPLAY.read_bytes().decode()
    replay = json.loads(raw)
    assert {frozenset(c) for c in replay["clauses"]} == {
        frozenset({"rulebook_key", "version", "clause_id", "text_sha256", "embedding"})
    }
    docs = [parse_document(p.read_bytes()) for p in corpus_files()]
    assert not [c.clause_id for d in docs for c in d.clauses if c.text in raw]
