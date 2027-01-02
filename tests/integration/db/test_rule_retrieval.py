"""Migration 0021: rulebooks, their embeddings, and the agent's rule lookup.

Eligibility comes before ranking: a payment sees only the rulebook for its own source and
class, in the version in force on its date, in its own tenant's pinned case. Embeddings
are plain arrays of the configured dimension, finite and not all zero.
"""

import hashlib
import json
import math
from collections.abc import Callable
from datetime import date
from pathlib import Path
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from spa.adapters.councils.leeds import SPEC as LEEDS
from spa.adapters.councils.synthetic import SPEC as SYNTHETIC
from spa.app.ai import EMBEDDING_DIMENSIONS
from spa.app.ingest import SourceSpec
from spa.db.agent_sql import rule_templates
from spa.db.rules import (
    EMBEDDING_MODEL,
    REPLAY_FORMAT,
    Pending,
    benchmark_inputs,
    export_embeddings,
    import_embeddings,
    load_document,
    pack_vector,
    pending_clauses,
    rank,
    store_embeddings,
)
from spa.domain.rules import (
    TOPICS,
    BenchmarkInputs,
    benchmark_problem,
    load_benchmark,
    parse_document,
)
from spa.rules import measure
from tests.integration.db.case_env import THREE, builder, cases, covered_world
from tests.integration.db.ingest_env import (
    TENANT_A,
    TENANT_B,
    Env,
    ingest_db,  # noqa: F401
    ingest_env,  # noqa: F401
)
from tests.integration.db.support import require_database, sqlstate
from tests.integration.db.test_agent_views import _tenant_case_ids, as_agent

require_database()
pytestmark = pytest.mark.integration

CORPORA = Path(__file__).resolve().parents[3] / "src" / "spa" / "corpora" / "rules"
BENCHMARK = (
    Path(__file__).resolve().parents[3]
    / "tests"
    / "fixtures"
    / "retrieval"
    / "camden-benchmark.json"
)
REPLAY = BENCHMARK.with_name("rule-embeddings.json")
MEASURED = BENCHMARK.with_name("camden-benchmark-report.json")
"""The benchmark report measured on the live index, 1 January 2027."""
BOOK = "brackenford-payment-rules"


async def _built(
    env: Env,
    september: list[list[str]],
    spec_of: Callable[[date], SourceSpec] = lambda _: SYNTHETIC,
) -> list[Any]:
    await covered_world(env, september, TENANT_A, spec_of=spec_of)
    result = await builder(env).run(TENANT_A)
    assert result.outcome.value == "SEALED", result
    return [c for c in await cases(env) if c.id in await _tenant_case_ids(env, TENANT_A)]


async def _load(env: Env, *names: str) -> None:
    for name in names:
        raw = (CORPORA / name).read_bytes()
        async with env.worker.begin() as worker:
            await load_document(worker, parse_document(raw), hashlib.sha256(raw).hexdigest())


async def _load_raw(env: Env, doc: dict[str, Any]) -> None:
    raw = json.dumps(doc).encode()
    async with env.worker.begin() as worker:
        await load_document(worker, parse_document(raw), hashlib.sha256(raw).hexdigest())


def _synthetic(version: int, effective: str, clauses: list[tuple[str, str]]) -> dict[str, Any]:
    """A synthetic rulebook version for ``leeds-spending``, built for one boundary test."""
    return {
        "format": "spa-rules/1", "document_key": "boundary-rules",
        "publisher": "Boundary (fictional)", "title": "Boundary rules (synthetic)",
        "version": version, "version_label": f"Version {version}", "effective_from": effective,
        "applies_source": "leeds-spending", "corpus_class": "SYNTHETIC",
        "licence": "synthetic", "licence_url": None,
        "attribution": "Synthetic rulebook for a test.", "source": {}, "extraction": {},
        "clauses": [
            {"clause_id": cid, "heading": f"Heading {cid}", "page": None, "text": body,
             "text_sha256": hashlib.sha256(body.encode()).hexdigest()}
            for cid, body in clauses
        ],
    }  # fmt: skip


async def _rules(env: Env, case: Any, tenant: UUID = TENANT_A) -> list[Any]:
    async with as_agent(env, tenant, case.id, case.revision_no) as agent:
        found = await agent.execute(
            text(
                "SELECT payment_id, rulebook_key, version, clause_id, effective_from, "
                "effective_to, provenance FROM spa.agent_rule ORDER BY payment_id, clause_id"
            )
        )
        return list(found)


async def _payments(env: Env, case: Any) -> dict[UUID, date]:
    rows = await env.sql(
        "SELECT p.id, p.payment_date FROM spa.case_payment cp JOIN spa.payment p "
        "ON p.tenant_id = cp.tenant_id AND p.id = cp.payment_id "
        "WHERE cp.case_id = :c AND cp.revision_no = :r",
        c=case.id,
        r=case.revision_no,
    )
    return {r.id: r.payment_date for r in rows}


async def test_each_payment_sees_only_the_version_in_force_on_its_date(env: Env) -> None:
    # Payments on 2, 5 and 8 September; version 2 takes effect on the 5th.
    await _load_raw(env, _synthetic(1, "2026-01-01", [("A1", "old text"), ("A2", "gone")]))
    await _load_raw(env, _synthetic(2, "2026-09-05", [("A1", "new text"), ("A3", "added")]))
    [case] = await _built(env, THREE)
    paid = await _payments(env, case)
    found = await _rules(env, case)
    by_payment: dict[UUID, set[tuple[int, str]]] = {}
    for r in found:
        assert r.rulebook_key == "boundary-rules" and r.provenance == "SYNTHETIC"
        by_payment.setdefault(r.payment_id, set()).add((r.version, r.clause_id))
    for payment, day in paid.items():
        expected = {(1, "A1"), (1, "A2")} if day < date(2026, 9, 5) else {(2, "A1"), (2, "A3")}
        assert by_payment[payment] == expected, day  # the boundary day is the new version's
    windows = {(r.version, r.effective_from, r.effective_to) for r in found}
    assert windows == {(1, date(2026, 1, 1), date(2026, 9, 5)), (2, date(2026, 9, 5), None)}


async def test_no_rule_applies_before_the_first_version(env: Env) -> None:
    await _load_raw(env, _synthetic(1, "2026-10-01", [("A1", "not yet")]))
    [case] = await _built(env, THREE)
    assert await _rules(env, case) == []


async def test_the_synthetic_rulebook_never_serves_a_published_payment(env: Env) -> None:
    await _load(env, f"{BOOK}-v1.json", f"{BOOK}-v2.json")
    [case] = await _built(env, THREE, spec_of=lambda _: LEEDS)
    assert await _rules(env, case) == []  # the explicit gap, not a synthetic rule


async def test_a_synthetic_payment_gets_the_synthetic_rulebook_in_force(env: Env) -> None:
    await _load(env, f"{BOOK}-v1.json", f"{BOOK}-v2.json")
    [case] = await _built(env, THREE)
    found = await _rules(env, case)
    assert {(r.rulebook_key, r.version) for r in found} == {(BOOK, 1)}  # September 2026
    assert len(found) == 3 * 10


async def test_another_tenant_sees_no_rule_for_the_case(env: Env) -> None:
    await _load(env, f"{BOOK}-v1.json")
    [case] = await _built(env, THREE)
    assert await _rules(env, case, tenant=TENANT_B) == []


async def test_the_lookup_ranks_only_the_payments_eligible_clauses(env: Env) -> None:
    await _load(env, f"{BOOK}-v1.json", f"{BOOK}-v2.json")
    [case] = await _built(env, THREE)
    payment = next(iter(await _payments(env, case)))
    query = TOPICS["duplicate_recovery"]
    args = {"payment_id": payment, "topic": "duplicate_recovery", "query": query,
            "query_sha256": hashlib.sha256(query.encode()).hexdigest()}  # fmt: skip
    for method in ("keyword", "hybrid"):
        sql = rule_templates(method)["find_rule"]
        async with as_agent(env, TENANT_A, case.id, case.revision_no) as agent:
            rows = list((await agent.execute(text(sql), args)).mappings())
        assert 1 <= len(rows) <= 3, method
        assert {(r["rulebook_key"], r["version"]) for r in rows} == {(BOOK, 1)}
        assert [r["rank"] for r in rows] == list(range(1, len(rows) + 1))
        assert all(r["payment_id"] == payment and r["topic"] == "duplicate_recovery" for r in rows)


async def test_hybrid_ranks_by_exact_cosine_where_keywords_match_nothing(env: Env) -> None:
    await _load(env, f"{BOOK}-v1.json")
    [case] = await _built(env, THREE)
    payment = next(iter(await _payments(env, case)))
    query = "zzqv xqzz"  # no English lexeme of any clause
    sha = hashlib.sha256(query.encode()).hexdigest()
    async with env.worker.begin() as worker:
        clauses = list(await worker.execute(
            text("SELECT rulebook_key, version, clause_id FROM spa.rule_clause ORDER BY ordinal")
        ))  # fmt: skip
        pending = [Pending(k, v, c, "", "0" * 64) for k, v, c in clauses]
        pending.append(Pending(None, None, None, query, sha))
        # Clause n points along axis n; the query along axis 8, so P9 is nearest.
        vectors = [_axis(n) for n in range(len(clauses))] + [_axis(8)]
        await store_embeddings(worker, pending, vectors)
    args = {"payment_id": payment, "topic": "payment_approval", "query": query,
            "query_sha256": sha}  # fmt: skip
    async with as_agent(env, TENANT_A, case.id, case.revision_no) as agent:
        keyword = list(await agent.execute(text(rule_templates("keyword")["find_rule"]), args))
        hybrid = list(await agent.execute(text(rule_templates("hybrid")["find_rule"]), args))
    assert keyword == []
    assert [r.clause_id for r in hybrid][:1] == ["P9"] and len(hybrid) == 3


def _axis(n: int) -> list[float]:
    vector = [0.001] * EMBEDDING_DIMENSIONS
    vector[n] = 1.0
    return vector


@pytest.mark.parametrize(
    "vector",
    [
        [0.0] * EMBEDDING_DIMENSIONS,
        [1.0] * (EMBEDDING_DIMENSIONS - 1),
        [1.0] * (EMBEDDING_DIMENSIONS + 1),
        [math.nan] + [1.0] * (EMBEDDING_DIMENSIONS - 1),
        [math.inf] + [1.0] * (EMBEDDING_DIMENSIONS - 1),
        [None] + [1.0] * (EMBEDDING_DIMENSIONS - 1),
    ],
    ids=["zero", "short", "long", "nan", "infinity", "null"],
)
async def test_an_invalid_embedding_is_refused_by_the_database(env: Env, vector: list[Any]) -> None:
    await _load(env, f"{BOOK}-v1.json")
    with pytest.raises(DBAPIError) as caught:
        async with env.worker.begin() as worker:
            await worker.execute(
                text(
                    "INSERT INTO spa.rule_clause_embedding (rulebook_key, version, clause_id, "
                    "model, embedding) VALUES (:k, 1, 'P1', :m, CAST(:e AS real[]))"
                ),
                {"k": BOOK, "m": EMBEDDING_MODEL, "e": vector},
            )
    assert sqlstate(caught.value) == "23514"


async def test_rules_are_insert_only_and_a_loaded_version_never_changes(env: Env) -> None:
    await _load(env, f"{BOOK}-v1.json")
    for statement in ("UPDATE spa.rule_clause SET body = 'changed'",
                      "DELETE FROM spa.rule_version", "TRUNCATE spa.rulebook CASCADE"):  # fmt: skip
        with pytest.raises(DBAPIError):
            await env.sql(statement)
    await _load(env, f"{BOOK}-v1.json")  # the same file again: unchanged
    changed = json.loads((CORPORA / f"{BOOK}-v1.json").read_text("utf-8"))
    changed["extraction"] = {"note": "another file"}
    with pytest.raises(ValueError, match="another file"):
        await _load_raw(env, changed)


async def test_the_benchmark_ranking_is_the_same_statement_over_explicit_eligibility(
    env: Env,
) -> None:
    await _load(env, "camden-part-47-2026-11-23.json", "camden-part-48-2026-11-23.json",
                f"{BOOK}-v1.json")  # fmt: skip
    async with env.worker.connect() as worker:
        found = await rank(
            worker, "Who approves the award of a revenue contract?", "keyword",
            source="camden-spending", corpus_class="PUBLISHED", as_of=date(2026, 11, 23),
            limit=10,
        )  # fmt: skip
        early = await rank(
            worker, "Who approves the award of a revenue contract?", "keyword",
            source="camden-spending", corpus_class="PUBLISHED", as_of=date(2026, 11, 22),
            limit=10,
        )  # fmt: skip
    assert found and all(k.startswith("camden-part-4") for k in found)
    assert early == []  # not in force before 23 November 2026


async def test_the_benchmark_counts_the_versions_in_force_and_their_vectors(env: Env) -> None:
    bench = load_benchmark(BENCHMARK.read_bytes())
    frozen = {(d["document_key"], d["version"], d["file_sha256"]) for d in bench.documents}
    questions = [q.question for q in bench.questions]

    async def inputs(connection: Any, on: date) -> BenchmarkInputs:
        return await benchmark_inputs(connection, source="camden-spending",
                                      corpus_class="PUBLISHED", as_of=on, questions=questions,
                                      topics=list(TOPICS.values()))  # fmt: skip

    async with env.worker.connect() as worker:
        empty = await inputs(worker, date(2026, 11, 23))
    assert benchmark_problem(empty, bench) == "corpus_empty"
    await _load(env, "camden-part-47-2026-11-23.json", "camden-part-48-2026-11-23.json",
                f"{BOOK}-v1.json")  # fmt: skip
    async with env.worker.begin() as worker:
        found = await inputs(worker, date(2026, 11, 23))
        assert found.versions == frozen and found.clauses > 0
        assert (found.clauses_embedded, found.questions_embedded) == (0, 0)
        assert benchmark_problem(found, bench) == "clause_embeddings_incomplete"
        camden = [p for p in await pending_clauses(worker) if p.rulebook_key != BOOK]
        await store_embeddings(worker, camden, [_axis(1)] * len(camden))
        texts = [Pending(None, None, None, q, hashlib.sha256(q.encode()).hexdigest())
                 for q in dict.fromkeys(questions)]  # fmt: skip
        await store_embeddings(worker, texts[:-1], [_axis(2)] * (len(texts) - 1))
    async with env.worker.connect() as worker:
        partial = await inputs(worker, date(2026, 11, 23))
        before = await inputs(worker, date(2026, 11, 22))
    assert partial.clauses_embedded == partial.clauses == found.clauses  # Brackenford's left out
    assert (partial.questions, partial.questions_embedded) == (len(texts), len(texts) - 1)
    assert benchmark_problem(partial, bench) == "question_embeddings_incomplete"
    assert before.versions == frozenset()  # not in force before 23 November 2026


async def test_a_replay_round_trips_and_refuses_changed_text(env: Env) -> None:
    await _load(env, f"{BOOK}-v1.json")
    query = TOPICS["payment_approval"]
    async with env.worker.connect() as worker:
        [(sha,)] = list(await worker.execute(text(
            "SELECT text_sha256 FROM spa.rule_clause WHERE clause_id = 'P2'"
        )))  # fmt: skip
    replay = {
        "format": REPLAY_FORMAT, "model": EMBEDDING_MODEL,
        "clauses": [{"rulebook_key": BOOK, "version": 1, "clause_id": "P2", "text_sha256": sha,
                     "embedding": pack_vector(_axis(1))}],
        "queries": [{"text_sha256": hashlib.sha256(query.encode()).hexdigest(), "query": query,
                     "embedding": pack_vector(_axis(2))}],
    }  # fmt: skip
    changed = json.loads(json.dumps(replay))
    changed["clauses"][0]["text_sha256"] = "f" * 64
    with pytest.raises(ValueError, match="same text"):
        async with env.worker.begin() as worker:
            await import_embeddings(worker, changed)
    async with env.worker.begin() as worker:
        assert await import_embeddings(worker, replay) == 2
    async with env.worker.connect() as worker:
        assert await export_embeddings(worker) == replay
    assert "Payment approval" not in json.dumps(replay)  # no clause text in a replay


async def test_the_recorded_embeddings_replay_the_measured_benchmark_offline(env: Env) -> None:
    # The live index's vectors, with no model call: the same ranks, scores and decision.
    await _load(env, *(p.name for p in sorted(CORPORA.glob("*.json"))))
    async with env.worker.begin() as worker:
        assert await import_embeddings(worker, json.loads(REPLAY.read_bytes())) == 139 + 68
    async with env.worker.connect() as worker:
        report = await measure(worker, load_benchmark(BENCHMARK.read_bytes()))
    measured = json.loads(MEASURED.read_bytes())
    del report["latency_ms"], measured["latency_ms"]  # timing is the machine's, not the replay's
    assert report == measured
    assert (report["decision"], report["development"]["chosen_rrf_k"]) == ("hybrid", 10)
    held = report["held_out"]
    assert (held["hybrid"]["hits"], held["keyword"]["hits"]) == (38, 30)


async def test_a_case_keeps_its_cases_and_rules_apart(env: Env) -> None:
    # The view adds nothing to what a case holds: its members are still the case's.
    await _load(env, f"{BOOK}-v1.json")
    [case] = await _built(env, THREE)
    assert {r.payment_id for r in await _rules(env, case)} == set(await _payments(env, case))
    assert [c.id for c in await cases(env)] == [case.id]
