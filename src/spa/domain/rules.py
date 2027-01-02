"""Procedure rules: versioned clauses, the version in force on a date, and retrieval's measure.

A rules document is one published or synthetic rulebook version, kept as a corpus file
(``spa-rules/1``) outside the code. It applies to one payment source and one corpus class:
a published rulebook only to published payments from that source, a synthetic one only to
synthetic payments, so fictional rules never meet genuine payments. A version is in force
from its ``effective_from`` until the next version's; a date before the first version has
none. Which clause a lookup returns is the retrieval code's job; what counts as a good
answer is fixed here, with the benchmark's frozen measure and decision.
"""

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from fractions import Fraction
from typing import Any, Final, Literal

FORMAT: Final = "spa-rules/1"
SYNTHETIC: Final = "SYNTHETIC"
PUBLISHED: Final = "PUBLISHED"
CLASSES: Final = (SYNTHETIC, PUBLISHED)
"""The corpus classes, spelled as the payment classes they may serve."""
OGL: Final = "OGL-UK-3.0"
FICTIONAL: Final = "(fictional)"
"""Every synthetic rulebook's publisher ends with this, so no reader takes it for a council's."""
CLAUSE_ID: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9().:' -]{0,63}")
KEY: Final = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
SOURCE: Final = re.compile(r"[a-z][a-z0-9-]{0,31}")

Method = Literal["keyword", "hybrid"]
METHODS: Final = ("keyword", "hybrid")
DEFAULT_METHOD: Final[Method] = "keyword"
"""Keyword retrieval until the held-out benchmark shows hybrid strictly better."""
RRF_K: Final = 60
"""Reciprocal rank fusion's constant until the development split tunes it."""
CANDIDATES: Final = 50
"""Each ranker's candidates before fusion."""
RESULTS: Final = 3
"""Clauses one agent lookup may release."""

TOPICS: Final[Mapping[str, str]] = {
    "duplicate_recovery": "recovering a duplicate payment or an overpayment from a supplier",
    "payment_approval": "who must approve a payment and the approval limits that apply",
    "bank_details_change": "checking a change to a supplier's bank details before paying",
    "purchase_order": "purchase order needed before a supplier invoice is paid",
    "credit_note": "credit notes and offsetting a supplier credit against a payment",
    "recurring_payment": "regular or recurring payments to the same supplier",
}
"""The procedure topics the agent may look up, each with its fixed query text."""


class CorpusError(ValueError):
    """A corpus file that isn't a valid ``spa-rules/1`` document."""


@dataclass(frozen=True, slots=True)
class Clause:
    """One clause as printed.

    Attributes:
        clause_id (str): Its number, unique in its document (``C4.1``, ``1(e)``).
        heading (str): Its section heading.
        text (str): Its wording, whitespace collapsed.
        text_sha256 (str): The SHA-256 of ``text``.
        page (int | None): The page it starts on, for a PDF source.
    """

    clause_id: str
    heading: str
    text: str
    text_sha256: str
    page: int | None


@dataclass(frozen=True, slots=True)
class RuleDocument:
    """One rulebook version.

    Attributes:
        document_key (str): The rulebook, across its versions.
        publisher (str): Who published it (``(fictional)`` for a synthetic one).
        title (str): Its title.
        version (int): Its version, from 1.
        version_label (str): How its publisher names the version.
        effective_from (date): The first day it is in force.
        applies_source (str): The payment source it governs (``leeds-spending``).
        corpus_class (str): ``SYNTHETIC`` or ``PUBLISHED``.
        licence (str): ``OGL-UK-3.0`` or ``synthetic``.
        licence_url (str | None): The licence, for a published one.
        attribution (str): The statement shown with every citation.
        source (Mapping[str, Any]): Where the text came from: the source file's hash.
        clauses (tuple[Clause, ...]): Its clauses, in document order.
    """

    document_key: str
    publisher: str
    title: str
    version: int
    version_label: str
    effective_from: date
    applies_source: str
    corpus_class: str
    licence: str
    licence_url: str | None
    attribution: str
    source: Mapping[str, Any]
    clauses: tuple[Clause, ...]


def _text(raw: Mapping[str, Any], key: str, limit: int = 500) -> str:
    value = raw.get(key)
    if not isinstance(value, str) or not value.strip() or len(value) > limit:
        raise CorpusError(f"{key} must be text of 1 to {limit} characters")
    return value


def _clause(raw: Any) -> Clause:
    if not isinstance(raw, dict):
        raise CorpusError("a clause must be an object")
    clause_id, text = _text(raw, "clause_id", 64), _text(raw, "text", 20_000)
    if not CLAUSE_ID.fullmatch(clause_id):
        raise CorpusError("clause_id has characters outside its form")
    digest = hashlib.sha256(text.encode()).hexdigest()
    if raw.get("text_sha256") != digest:
        raise CorpusError(f"{clause_id}: text_sha256 doesn't match its text")
    page = raw.get("page")
    if page is not None and (not isinstance(page, int) or isinstance(page, bool) or page < 1):
        raise CorpusError(f"{clause_id}: page must be a positive integer")
    return Clause(clause_id, _text(raw, "heading"), text, digest, page)


def parse_document(raw: bytes) -> RuleDocument:
    """Read and check one corpus file.

    Args:
        raw (bytes): The file's bytes, UTF-8 JSON.

    Returns:
        RuleDocument: The document.

    Raises:
        CorpusError: For anything outside ``spa-rules/1``: an unknown class, a published
            document without its open licence, a synthetic one not labelled fictional, a
            clause whose hash doesn't match its text, or a repeated clause number.
    """
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CorpusError("not UTF-8 JSON") from exc
    if not isinstance(data, dict) or data.get("format") != FORMAT:
        raise CorpusError(f"format must be {FORMAT}")
    key, source = _text(data, "document_key", 64), _text(data, "applies_source", 32)
    if not KEY.fullmatch(key) or not SOURCE.fullmatch(source):
        raise CorpusError("document_key and applies_source must be lower-case codes")
    version = data.get("version")
    if not isinstance(version, int) or isinstance(version, bool) or version < 1:
        raise CorpusError("version must be a positive integer")
    try:
        effective = date.fromisoformat(_text(data, "effective_from", 10))
    except ValueError as exc:
        raise CorpusError("effective_from must be an ISO date") from exc
    cls, licence, publisher = data.get("corpus_class"), data.get("licence"), data.get("publisher")
    url = data.get("licence_url")
    if cls == PUBLISHED:
        if licence != OGL or not isinstance(url, str) or not url.startswith("https://"):
            raise CorpusError("a published rulebook needs its open licence and its https link")
    elif cls == SYNTHETIC:
        if licence != "synthetic" or url is not None:
            raise CorpusError("a synthetic rulebook has the synthetic licence and no link")
        if not isinstance(publisher, str) or not publisher.endswith(FICTIONAL):
            raise CorpusError(f"a synthetic rulebook's publisher must end with {FICTIONAL}")
    else:
        raise CorpusError(f"corpus_class must be one of {CLASSES}")
    clauses = data.get("clauses")
    if not isinstance(clauses, list) or not clauses:
        raise CorpusError("a document needs at least one clause")
    parsed = tuple(_clause(c) for c in clauses)
    if len({c.clause_id for c in parsed}) != len(parsed):
        raise CorpusError("clause ids must be unique in a document")
    found = data.get("source")
    return RuleDocument(
        key, _text(data, "publisher"), _text(data, "title"), version,
        _text(data, "version_label", 64), effective, source, cls, licence,
        url, _text(data, "attribution", 1_000), found if isinstance(found, dict) else {}, parsed,
    )  # fmt: skip


def in_force(versions: Mapping[int, date], on: date) -> int | None:
    """The version in force on a date: the latest that took effect on or before it.

    Args:
        versions (Mapping[int, date]): Each version's ``effective_from``.
        on (date): The payment date.

    Returns:
        int | None: The version, or None before the first took effect.
    """
    started = [(effective, v) for v, effective in versions.items() if effective <= on]
    return max(started)[1] if started else None


def clause_key(document_key: str, clause_id: str) -> str:
    """One clause's key across documents, as the benchmark labels it."""
    return f"{document_key}/{clause_id}"


def rank_of_first(ranked: Sequence[str], relevant: frozenset[str], depth: int) -> int | None:
    """The 1-based rank of the first relevant key within ``depth``, or None."""
    return next((i for i, k in enumerate(ranked[:depth], start=1) if k in relevant), None)


def rrf(rankings: Sequence[Sequence[str]], k: int) -> list[str]:
    """Reciprocal rank fusion: each key scores the sum of 1/(k + rank) over the rankings.

    The reference for the SQL fusion: exact fractions, ties by key.

    Args:
        rankings (Sequence[Sequence[str]]): Each ranker's keys, best first.
        k (int): The fusion constant.

    Returns:
        list[str]: Every ranked key, best first.
    """
    scores: dict[str, Fraction] = {}
    for ranking in rankings:
        for rank, key in enumerate(ranking, start=1):
            scores[key] = scores.get(key, Fraction(0)) + Fraction(1, k + rank)
    return sorted(scores, key=lambda key: (-scores[key], key))


@dataclass(frozen=True, slots=True)
class Question:
    """One labelled benchmark question.

    Attributes:
        id (str): Its id.
        split (str): ``development`` or ``held_out``.
        question (str): The investigator's question.
        relevant (frozenset[str]): The clause keys that answer it.
    """

    id: str
    split: str
    question: str
    relevant: frozenset[str]


@dataclass(frozen=True, slots=True)
class Benchmark:
    """The frozen benchmark.

    Attributes:
        questions (tuple[Question, ...]): Every question, in file order.
        cutoff (int): The hit cut-off (5).
        depth (int): The reciprocal-rank depth (10).
        grid (tuple[int, ...]): The fusion constants tuned on development.
        eligibility (Mapping[str, str]): The source, class and date every question asks about.
        documents (tuple[Mapping[str, Any], ...]): The corpus files, with their hashes.
    """

    questions: tuple[Question, ...]
    cutoff: int
    depth: int
    grid: tuple[int, ...]
    eligibility: Mapping[str, str]
    documents: tuple[Mapping[str, Any], ...]

    def split(self, name: str) -> tuple[Question, ...]:
        """The questions of one split."""
        return tuple(q for q in self.questions if q.split == name)


BENCHMARK_SHA256: Final = "7196ec2948ba8d60752a56b7032dab62bfdcc2caf1b54b9f694ddcab5a96945a"
"""The benchmark file as frozen before any retrieval ran; any other file is refused."""


def split_of(question_id: str) -> str:
    """The frozen split rule."""
    digest = int(hashlib.sha256(question_id.encode()).hexdigest(), 16)
    return "development" if digest % 3 == 0 else "held_out"


def load_benchmark(raw: bytes, *, expected: str = BENCHMARK_SHA256) -> Benchmark:
    """Read the frozen benchmark, refusing any file but the frozen one.

    Args:
        raw (bytes): The file.
        expected (str): Its frozen SHA-256.

    Returns:
        Benchmark: The benchmark.

    Raises:
        CorpusError: If the file isn't the frozen one, or a split breaks the split rule.
    """
    if hashlib.sha256(raw).hexdigest() != expected:
        raise CorpusError("the benchmark file isn't the frozen one")
    data = json.loads(raw.decode("utf-8"))
    questions = tuple(
        Question(
            q["id"],
            q["split"],
            q["question"],
            frozenset(clause_key(r["document_key"], r["clause_id"]) for r in q["relevant"]),
        )
        for q in data["questions"]
    )
    if any(q.split != split_of(q.id) or not q.relevant for q in questions):
        raise CorpusError("a question breaks the split rule or has no relevant clause")
    measure, tuning = data["measure"], data["methods"]["tuning"]
    return Benchmark(
        questions, measure["cutoff"], measure["rank_depth"], tuple(tuning["grid"]),
        data["corpus"]["eligibility"], tuple(data["corpus"]["documents"]),
    )  # fmt: skip


@dataclass(frozen=True, slots=True)
class Score:
    """One method on one split.

    Attributes:
        hits (int): Questions with a relevant clause in the top ``cutoff``.
        n (int): Questions scored.
        mrr (Fraction): Mean reciprocal rank of the first relevant clause within the depth.
    """

    hits: int
    n: int
    mrr: Fraction

    def as_json(self) -> dict[str, Any]:
        """The score as reported: counts, the rate and the reciprocal rank to 4 places."""
        rate = round(self.hits / self.n, 4) if self.n else None
        return {"hits": self.hits, "n": self.n, "hit_rate": rate, "mrr": round(float(self.mrr), 4)}


def score(
    rankings: Mapping[str, Sequence[str]], questions: Sequence[Question], cutoff: int, depth: int
) -> Score:
    """Score rankings against the labels.

    Args:
        rankings (Mapping[str, Sequence[str]]): Each question id's ranked clause keys.
        questions (Sequence[Question]): The questions to score; each must have a ranking.
        cutoff (int): The hit cut-off.
        depth (int): The reciprocal-rank depth.

    Returns:
        Score: Hits, count and mean reciprocal rank.
    """
    hits, total = 0, Fraction(0)
    for q in questions:
        rank = rank_of_first(rankings[q.id], q.relevant, depth)
        hits += rank is not None and rank <= cutoff
        total += Fraction(1, rank) if rank is not None else 0
    return Score(hits, len(questions), total / len(questions) if questions else Fraction(0))


def tune(development: Mapping[int, Score]) -> int:
    """The fusion constant the frozen rule picks from the development scores.

    Most hits, then the higher reciprocal rank, then the smaller constant.
    """
    return min(development, key=lambda k: (-development[k].hits, -development[k].mrr, k))


def decide(keyword: Score, hybrid: Score) -> Method:
    """The frozen decision: hybrid only on strictly more held-out hits; a tie keeps keyword."""
    return "hybrid" if hybrid.hits > keyword.hits else "keyword"


@dataclass(frozen=True, slots=True)
class BenchmarkInputs:
    """What the database holds for the benchmark's eligibility, under the embedding model.

    Attributes:
        versions (frozenset[tuple[str, int, str]]): Each version in force: rulebook key,
            version and file hash.
        clauses (int): Their clauses.
        clauses_embedded (int): Of those, the ones with the model's embedding.
        questions (int): The distinct benchmark questions.
        questions_embedded (int): Of those, the ones with the model's embedding.
        topics (int): The lookup's topic queries.
        topics_embedded (int): Of those, the ones with the model's embedding.
    """

    versions: frozenset[tuple[str, int, str]]
    clauses: int
    clauses_embedded: int
    questions: int
    questions_embedded: int
    topics: int
    topics_embedded: int


def benchmark_problem(inputs: BenchmarkInputs, bench: Benchmark) -> str | None:
    """Why the comparison would be invalid, or None: checked before anything is scored.

    Only the frozen versions, from the frozen files, may be in force, and every clause and
    question needs the model's vector, or hybrid would be scored on a partial ranking.
    Topic coverage is the lookup's concern, not the comparison's.
    """
    frozen = {(d["document_key"], d["version"], d["file_sha256"]) for d in bench.documents}
    if not inputs.versions or not inputs.clauses:
        return "corpus_empty"
    if inputs.versions != frozen:
        return "corpus_mismatch"
    if inputs.clauses_embedded != inputs.clauses:
        return "clause_embeddings_incomplete"
    if inputs.questions_embedded != inputs.questions:
        return "question_embeddings_incomplete"
    return None
