"""Rules corpus files, the version in force, and the benchmark's frozen measure."""

import hashlib
import json
from datetime import date
from fractions import Fraction
from pathlib import Path
from typing import Any

import pytest

from spa.domain import rules
from spa.domain.rules import (
    CorpusError,
    Question,
    Score,
    decide,
    in_force,
    load_benchmark,
    parse_document,
    rrf,
    score,
    split_of,
    tune,
)

ROOT = Path(__file__).resolve().parents[3]
CORPORA = ROOT / "src" / "spa" / "corpora" / "rules"
BENCHMARK = ROOT / "tests" / "fixtures" / "retrieval" / "camden-benchmark.json"


def _doc(**change: Any) -> dict[str, Any]:
    text = "Payments over the limit need a second approver."
    base: dict[str, Any] = {
        "format": "spa-rules/1", "document_key": "test-rules", "publisher": "Test (fictional)",
        "title": "Test rules", "version": 1, "version_label": "v1", "effective_from": "2026-01-01",
        "applies_source": "leeds-spending", "corpus_class": "SYNTHETIC", "licence": "synthetic",
        "licence_url": None, "attribution": "Synthetic.",
        "clauses": [{"clause_id": "1", "heading": "Approval", "text": text,
                     "text_sha256": hashlib.sha256(text.encode()).hexdigest()}],
    }  # fmt: skip
    return base | change


def _raw(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc).encode()


def test_every_committed_corpus_file_parses() -> None:
    files = sorted(CORPORA.glob("*.json"))
    assert files
    for path in files:
        parsed = parse_document(path.read_bytes())
        assert parsed.clauses


def test_camden_documents_are_published_with_attribution_and_source_hashes() -> None:
    for key, pages, digest in (
        ("camden-part-47", 13, "da34513311c087b9"),
        ("camden-part-48", 16, "819f85aa1fc617c3"),
    ):
        doc = parse_document((CORPORA / f"{key}-2026-11-23.json").read_bytes())
        assert (doc.corpus_class, doc.licence, doc.effective_from) == (
            "PUBLISHED", "OGL-UK-3.0", date(2026, 11, 23),
        )  # fmt: skip
        assert doc.attribution.startswith("Contains public sector information licensed under")
        assert "London Borough of Camden" in doc.attribution
        assert doc.source["pages"] == pages
        assert doc.source["file_sha256"].startswith(digest)


def test_a_published_document_needs_its_licence_and_link() -> None:
    published = {"corpus_class": "PUBLISHED", "licence": "OGL-UK-3.0"}
    with pytest.raises(CorpusError, match="licence"):
        parse_document(_raw(_doc(**published)))
    ok = parse_document(_raw(_doc(**published, licence_url="https://example.test/ogl")))
    assert ok.corpus_class == "PUBLISHED"


def test_a_synthetic_document_must_be_labelled_fictional() -> None:
    with pytest.raises(CorpusError, match="fictional"):
        parse_document(_raw(_doc(publisher="Leeds City Council")))


@pytest.mark.parametrize(
    "change",
    [
        {"format": "spa-rules/0"},
        {"corpus_class": "MIXED"},
        {"version": 0},
        {"effective_from": "1 Jan 2026"},
        {"document_key": "Bad Key"},
        {"clauses": []},
    ],
)
def test_a_malformed_document_is_refused(change: dict[str, Any]) -> None:
    with pytest.raises(CorpusError):
        parse_document(_raw(_doc(**change)))


def test_a_clause_whose_hash_doesnt_match_its_text_is_refused() -> None:
    doc = _doc()
    doc["clauses"][0]["text"] += " Edited."
    with pytest.raises(CorpusError, match="text_sha256"):
        parse_document(_raw(doc))


def test_a_repeated_clause_number_is_refused() -> None:
    doc = _doc()
    doc["clauses"] = doc["clauses"] * 2
    with pytest.raises(CorpusError, match="unique"):
        parse_document(_raw(doc))


@pytest.mark.parametrize(
    ("on", "expected"),
    [
        (date(2025, 3, 31), None),  # before the first version: no rule at all
        (date(2025, 4, 1), 1),  # its first day
        (date(2026, 9, 30), 1),  # the last day before it is superseded
        (date(2026, 10, 1), 2),  # the successor's first day
        (date(2030, 1, 1), 2),
    ],
)
def test_the_version_in_force_is_the_latest_that_took_effect(on: date, expected: int) -> None:
    assert in_force({1: date(2025, 4, 1), 2: date(2026, 10, 1)}, on) == expected


def test_rrf_sums_reciprocal_ranks_and_breaks_ties_by_key() -> None:
    fused = rrf([["a", "b", "c"], ["c", "a"]], 60)
    # a: 1/61 + 1/62; c: 1/63 + 1/61; b: 1/62.
    assert fused == ["a", "c", "b"]
    assert rrf([["x"], ["y"]], 10) == ["x", "y"]  # equal scores: by key


def test_score_counts_hits_at_the_cutoff_and_reciprocal_rank_to_the_depth() -> None:
    questions = [
        Question("q1", "held_out", "?", frozenset({"d/1"})),
        Question("q2", "held_out", "?", frozenset({"d/2"})),
        Question("q3", "held_out", "?", frozenset({"d/3"})),
    ]
    ranked = {
        "q1": ["d/1"],
        "q2": ["x", "x2", "x3", "x4", "x5", "d/2"],  # rank 6: no hit, still counted in MRR
        "q3": ["x"] * 10 + ["d/3"],  # rank 11: beyond the depth
    }
    found = score(ranked, questions, cutoff=5, depth=10)
    assert (found.hits, found.n) == (1, 3)
    assert found.mrr == (Fraction(1) + Fraction(1, 6)) / 3


def test_tuning_prefers_hits_then_reciprocal_rank_then_the_smaller_constant() -> None:
    scores = {10: Score(5, 8, Fraction(1, 2)), 30: Score(6, 8, Fraction(1, 3)),
              60: Score(6, 8, Fraction(1, 3))}  # fmt: skip
    assert tune(scores) == 30


def test_hybrid_ships_only_on_strictly_more_held_out_hits() -> None:
    keyword = Score(20, 38, Fraction(1, 2))
    assert decide(keyword, Score(21, 38, Fraction(0))) == "hybrid"
    assert decide(keyword, Score(20, 38, Fraction(9, 10))) == "keyword"  # a tie keeps keyword
    assert decide(keyword, Score(19, 38, Fraction(1))) == "keyword"


def test_the_frozen_benchmark_loads_and_keeps_its_split_rule() -> None:
    bench = load_benchmark(BENCHMARK.read_bytes())
    assert len(bench.questions) == 62
    assert (len(bench.split("development")), len(bench.split("held_out"))) == (24, 38)
    assert all(q.split == split_of(q.id) for q in bench.questions)
    assert (bench.cutoff, bench.depth, bench.grid) == (5, 10, (10, 30, 60))


def test_every_relevance_label_names_a_clause_in_the_frozen_corpus() -> None:
    bench = load_benchmark(BENCHMARK.read_bytes())
    known = set()
    for d in bench.documents:
        raw = (ROOT / d["file"]).read_bytes()
        assert hashlib.sha256(raw).hexdigest() == d["file_sha256"]  # the corpus is frozen too
        doc = parse_document(raw)
        known |= {rules.clause_key(doc.document_key, c.clause_id) for c in doc.clauses}
    assert {k for q in bench.questions for k in q.relevant} <= known


def test_a_changed_benchmark_is_refused() -> None:
    raw = BENCHMARK.read_bytes().replace(b"q01", b"q00", 1)
    with pytest.raises(CorpusError, match="frozen"):
        load_benchmark(raw)


# --- The benchmark refuses to compare on anything but the frozen corpus, fully embedded ---

FROZEN_VERSIONS = frozenset({
    ("camden-part-47", 1, "da982b5cde0390a2fc31050c10681197d4db360ea09a41ad2e9dc3aad9c6a702"),
    ("camden-part-48", 1, "adf9eda06f885b03172bf65f6465fd171be7032d67f6f0b48a1887b8a07793f4"),
})  # fmt: skip


def _inputs(**overrides: Any) -> rules.BenchmarkInputs:
    found: dict[str, Any] = {"versions": FROZEN_VERSIONS, "clauses": 120, "clauses_embedded": 120,
             "questions": 62, "questions_embedded": 62, "topics": 6,
             "topics_embedded": 6}  # fmt: skip
    found.update(overrides)
    return rules.BenchmarkInputs(**found)


@pytest.mark.parametrize(
    ("inputs", "problem"),
    [
        (_inputs(), None),
        (_inputs(topics_embedded=0), None),  # topics serve the lookup, not the comparison
        (_inputs(versions=frozenset(), clauses=0, clauses_embedded=0), "corpus_empty"),
        (_inputs(versions=frozenset(list(FROZEN_VERSIONS)[:1])), "corpus_mismatch"),
        (_inputs(versions=FROZEN_VERSIONS | {("camden-part-49", 1, "0" * 64)}), "corpus_mismatch"),
        (_inputs(versions=frozenset(
            (k, 2 if k.endswith("47") else v, s) for k, v, s in FROZEN_VERSIONS)),
         "corpus_mismatch"),  # a later version in force on the frozen date
        (_inputs(versions=frozenset(
            (k, v, "f" * 64 if k.endswith("48") else s) for k, v, s in FROZEN_VERSIONS)),
         "corpus_mismatch"),  # the same version from another file
        (_inputs(clauses_embedded=0), "clause_embeddings_incomplete"),
        (_inputs(clauses_embedded=119), "clause_embeddings_incomplete"),  # or another model's
        (_inputs(questions_embedded=0), "question_embeddings_incomplete"),
        (_inputs(questions_embedded=61), "question_embeddings_incomplete"),
    ],
    ids=["complete", "no-topics", "empty", "one-document", "extra-document", "other-version",
         "other-file", "no-clause-vectors", "partial-clause-vectors", "no-question-vectors",
         "partial-question-vectors"],
)  # fmt: skip
def test_the_benchmark_refuses_any_input_but_the_frozen_fully_embedded_corpus(
    inputs: rules.BenchmarkInputs, problem: str | None
) -> None:
    bench = load_benchmark(BENCHMARK.read_bytes())
    assert rules.benchmark_problem(inputs, bench) == problem
