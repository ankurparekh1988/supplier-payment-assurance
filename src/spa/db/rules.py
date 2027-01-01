"""Procedure rules in PostgreSQL: loading corpus files, embeddings, and the one ranking.

Rulebooks are shared reference data (migration 0021): no tenant column, insert-only, read
through a payment. ``IN_FORCE`` is the one eligibility rule: a rulebook serves a payment
only from the payment's own source and class, in the version in force on its date. Every
lookup ranks only rows that passed it, with :func:`ranking_sql`: PostgreSQL full-text
search for ``keyword``, and for ``hybrid`` that ranking fused with exact cosine similarity
over ``real[]`` embeddings by reciprocal rank fusion. The agent's template and the
benchmark both use it, so what is measured is what runs.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

import base64
import hashlib
import json
import math
import struct
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from spa.app.ai import EMBEDDING_DIMENSIONS
from spa.domain.rules import CANDIDATES, RRF_K, BenchmarkInputs, Method, RuleDocument

EMBEDDING_MODEL: Final = f"text-embedding-3-large/{EMBEDDING_DIMENSIONS}"
"""The model and dimensions every stored embedding was made with."""

# A rulebook version's successor, and whether the version is in force on a date (alias v).
NEXT_EFFECTIVE = (
    "(SELECT min(n.effective_from) FROM spa.rule_version n "
    "WHERE n.rulebook_key = v.rulebook_key AND n.effective_from > v.effective_from)"
)
IN_FORCE = (
    "b.applies_source = {source} AND b.corpus_class = {cls} "
    "AND v.rulebook_key = b.key AND v.effective_from <= {on} "
    f"AND ({NEXT_EFFECTIVE} IS NULL OR {NEXT_EFFECTIVE} > {{on}})"
)
"""The eligibility rule over ``rulebook b`` and ``rule_version v``, applied before ranking."""
CLAUSE_COLUMNS = (
    "v.rulebook_key, v.version, v.version_label, v.effective_from, "
    f"{NEXT_EFFECTIVE} AS effective_to, b.publisher, b.title, b.corpus_class AS provenance, "
    "b.licence, b.licence_url, b.attribution, c.clause_id, c.ordinal, c.heading, c.body, "
    "c.text_sha256, c.tsv, e.embedding"
)
CLAUSE_JOINS = (
    "JOIN spa.rule_clause c ON c.rulebook_key = v.rulebook_key AND c.version = v.version "
    "LEFT JOIN spa.rule_clause_embedding e ON e.rulebook_key = c.rulebook_key "
    f"AND e.version = c.version AND e.clause_id = c.clause_id AND e.model = '{EMBEDDING_MODEL}'"
)

_KEY = 'rulebook_key, clause_id COLLATE "C"'
# The question's English lexemes, any of which may match.
_QUERY = "(SELECT replace(plainto_tsquery('english', :query)::text, ' & ', ' | ')::tsquery AS q)"
_QUERY_EMBEDDING = (
    "(SELECT embedding FROM {queries} "
    f"WHERE text_sha256 = :query_sha256 AND model = '{EMBEDDING_MODEL}')"
)
QUERIES = "spa.rule_query_embedding"
"""The stored query embeddings; the agent reads them through ``spa.agent_rule_query``."""
_COSINE = (
    "(SELECT sum(a::float8 * b::float8) / (sqrt(sum(a::float8 * a::float8)) "
    "* sqrt(sum(b::float8 * b::float8))) FROM unnest(e.embedding, {query}) AS t(a, b))"
)


def ranking_sql(
    eligible: str,
    method: Method,
    *,
    columns: str,
    limit: str,
    rrf_k: str = ":rrf_k",
    queries: str = QUERIES,
) -> str:
    """The one ranking over rows that already passed eligibility.

    Args:
        eligible (str): A SELECT yielding :data:`CLAUSE_COLUMNS` (plus any ``columns``).
        method (Method): ``keyword``, or ``hybrid`` (needs ``:query_sha256``'s embedding).
        columns (str): The eligible columns to return, with ``score`` and ``rank``.
        limit (str): The row limit, a constant or a bound parameter.
        rrf_k (str): Hybrid's fusion constant, a constant or a bound parameter.
        queries (str): The relation holding query embeddings, for hybrid.

    Returns:
        str: A statement taking ``:query`` (and for hybrid ``:query_sha256``).
    """
    keyword = (
        f"kw AS (SELECT rulebook_key, clause_id, row_number() OVER "
        f"(ORDER BY ts_rank(e.tsv, q.q, 1) DESC, {_KEY}) AS r "
        f"FROM eligible e, {_QUERY} q WHERE e.tsv @@ q.q ORDER BY r LIMIT {CANDIDATES})"
    )
    if method == "keyword":
        fused = "fused AS (SELECT rulebook_key, clause_id, 1.0 / r AS score FROM kw)"
        ctes = [keyword, fused]
    else:
        cosine = _COSINE.format(query=_QUERY_EMBEDDING.format(queries=queries))
        vector = (
            f"vec AS (SELECT rulebook_key, clause_id, row_number() OVER "
            f"(ORDER BY s DESC, {_KEY}) AS r FROM (SELECT rulebook_key, clause_id, "
            f"{cosine} AS s FROM eligible e WHERE e.embedding IS NOT NULL) scored "
            f"WHERE s IS NOT NULL ORDER BY r LIMIT {CANDIDATES})"
        )
        fused = (
            f"fused AS (SELECT rulebook_key, clause_id, sum(1.0 / ({rrf_k} + r)) AS score "
            "FROM (SELECT * FROM kw UNION ALL SELECT * FROM vec) both_ranks "
            "GROUP BY rulebook_key, clause_id)"
        )
        ctes = [keyword, vector, fused]
    return (
        f"WITH eligible AS MATERIALIZED ({eligible}), {', '.join(ctes)} "
        f"SELECT {columns}, f.score, row_number() OVER "
        f'(ORDER BY f.score DESC, e.rulebook_key, e.clause_id COLLATE "C") AS rank '
        "FROM fused f JOIN eligible e USING (rulebook_key, clause_id) "
        f"ORDER BY rank LIMIT {limit}"
    )


def benchmark_eligible() -> str:
    """The clauses in force for an explicit source, class and date (the benchmark's)."""
    on = "CAST(:as_of AS date)"
    rule = IN_FORCE.format(source=":source", cls=":corpus_class", on=on)
    return (
        f"SELECT {CLAUSE_COLUMNS} FROM spa.rulebook b, spa.rule_version v {CLAUSE_JOINS} "
        f"WHERE {rule}"
    )


BENCHMARK_COLUMNS = "e.rulebook_key, e.clause_id"


@dataclass(frozen=True, slots=True)
class Pending:
    """A text still to be embedded: a clause (``clause_id`` set) or a query."""

    rulebook_key: str | None
    version: int | None
    clause_id: str | None
    text: str
    text_sha256: str


def embedding_input(heading: str, body: str) -> str:
    """What a clause is embedded as: its heading, a newline, its text."""
    return f"{heading}\n{body}"


def checked_embedding(vector: Sequence[float]) -> list[float]:
    """An embedding fit to store: the configured dimension, finite, not all zero.

    Raises:
        ValueError: Otherwise, before anything is written.
    """
    values = [float(v) for v in vector]
    if len(values) != EMBEDDING_DIMENSIONS:
        raise ValueError(f"an embedding must have {EMBEDDING_DIMENSIONS} dimensions")
    if not all(math.isfinite(v) for v in values):
        raise ValueError("an embedding must be finite")
    if math.fsum(v * v for v in values) <= 0:
        raise ValueError("an embedding must not be all zero")
    return values


async def load_document(connection: AsyncConnection, doc: RuleDocument, file_sha256: str) -> str:
    """Insert one rulebook version, or confirm it is already there unchanged.

    Args:
        connection (AsyncConnection): A worker connection, in a transaction.
        doc (RuleDocument): The parsed corpus file.
        file_sha256 (str): The file's SHA-256, recorded with the version.

    Returns:
        str: ``loaded`` or ``unchanged``.

    Raises:
        ValueError: If the rulebook exists with other metadata, or the version with
            another file: a loaded version is never changed.
    """
    book = {
        "key": doc.document_key, "publisher": doc.publisher, "title": doc.title,
        "applies_source": doc.applies_source, "corpus_class": doc.corpus_class,
        "licence": doc.licence, "licence_url": doc.licence_url, "attribution": doc.attribution,
    }  # fmt: skip
    found = (
        (
            await connection.execute(
                text(
                    "SELECT key, publisher, title, applies_source, corpus_class, licence, "
                    "licence_url, attribution FROM spa.rulebook WHERE key = :key"
                ),
                {"key": doc.document_key},
            )
        )
        .mappings()
        .first()
    )
    if found is None:
        await connection.execute(
            text(
                "INSERT INTO spa.rulebook (key, publisher, title, applies_source, corpus_class, "
                "licence, licence_url, attribution) VALUES (:key, :publisher, :title, "
                ":applies_source, :corpus_class, :licence, :licence_url, :attribution)"
            ),
            book,
        )
    elif dict(found) != book:
        raise ValueError("the rulebook is already loaded with other metadata")
    version = (
        await connection.execute(
            text(
                "SELECT file_sha256 FROM spa.rule_version "
                "WHERE rulebook_key = :key AND version = :version"
            ),
            {"key": doc.document_key, "version": doc.version},
        )
    ).scalar()
    if version is not None:
        if version != file_sha256:
            raise ValueError("this rulebook version is already loaded from another file")
        return "unchanged"
    await connection.execute(
        text(
            "INSERT INTO spa.rule_version (rulebook_key, version, version_label, effective_from, "
            "file_sha256, source) VALUES (:key, :version, :label, :effective, :sha, "
            "CAST(:source AS jsonb))"
        ),
        {
            "key": doc.document_key, "version": doc.version, "label": doc.version_label,
            "effective": doc.effective_from, "sha": file_sha256, "source": _json(doc.source),
        },
    )  # fmt: skip
    await connection.execute(
        text(
            "INSERT INTO spa.rule_clause (rulebook_key, version, clause_id, ordinal, heading, "
            "body, text_sha256, page) VALUES (:key, :version, :clause_id, :ordinal, :heading, "
            ":body, :sha, :page)"
        ),
        [
            {
                "key": doc.document_key,
                "version": doc.version,
                "clause_id": c.clause_id,
                "ordinal": n,
                "heading": c.heading,
                "body": c.text,
                "sha": c.text_sha256,
                "page": c.page,
            }
            for n, c in enumerate(doc.clauses, start=1)
        ],
    )
    return "loaded"


def _json(value: Mapping[str, Any]) -> str:
    return json.dumps(value, sort_keys=True)


async def pending_clauses(connection: AsyncConnection) -> list[Pending]:
    """Every loaded clause without an embedding for :data:`EMBEDDING_MODEL`, in order."""
    rows = await connection.execute(
        text(
            "SELECT c.rulebook_key, c.version, c.clause_id, c.heading, c.body "
            "FROM spa.rule_clause c WHERE NOT EXISTS (SELECT 1 FROM spa.rule_clause_embedding e "
            "WHERE e.rulebook_key = c.rulebook_key AND e.version = c.version "
            "AND e.clause_id = c.clause_id AND e.model = :model) "
            "ORDER BY c.rulebook_key, c.version, c.ordinal"
        ),
        {"model": EMBEDDING_MODEL},
    )
    found = []
    for key, version, clause_id, heading, body in rows:
        value = embedding_input(heading, body)
        found.append(Pending(key, version, clause_id, value, _sha(value)))
    return found


async def pending_queries(connection: AsyncConnection, queries: Sequence[str]) -> list[Pending]:
    """The queries, in order and without repeats, that have no stored embedding yet."""
    unique = list(dict.fromkeys(queries))
    stored = set(
        (
            await connection.execute(
                text(
                    "SELECT text_sha256 FROM spa.rule_query_embedding "
                    "WHERE model = :model AND text_sha256 = ANY(:shas)"
                ),
                {"model": EMBEDDING_MODEL, "shas": [_sha(q) for q in unique]},
            )
        ).scalars()
    )
    return [Pending(None, None, None, q, _sha(q)) for q in unique if _sha(q) not in stored]


async def store_embeddings(
    connection: AsyncConnection, pending: Sequence[Pending], vectors: Sequence[Sequence[float]]
) -> None:
    """Store one embedding per pending text, all checked before any is written.

    Raises:
        ValueError: If the counts differ or any vector is unfit (:func:`checked_embedding`).
    """
    if len(pending) != len(vectors):
        raise ValueError("one embedding per text")
    checked = [checked_embedding(v) for v in vectors]
    clauses = [(p, v) for p, v in zip(pending, checked, strict=True) if p.clause_id is not None]
    queries = [(p, v) for p, v in zip(pending, checked, strict=True) if p.clause_id is None]
    if clauses:
        await connection.execute(
            text(
                "INSERT INTO spa.rule_clause_embedding (rulebook_key, version, clause_id, model, "
                "embedding) VALUES (:key, :version, :clause_id, :model, :embedding)"
            ),
            [
                {
                    "key": p.rulebook_key,
                    "version": p.version,
                    "clause_id": p.clause_id,
                    "model": EMBEDDING_MODEL,
                    "embedding": v,
                }
                for p, v in clauses
            ],
        )
    if queries:
        await connection.execute(
            text(
                "INSERT INTO spa.rule_query_embedding (text_sha256, model, query, embedding) "
                "VALUES (:sha, :model, :query, :embedding)"
            ),
            [
                {"sha": p.text_sha256, "model": EMBEDDING_MODEL, "query": p.text, "embedding": v}
                for p, v in queries
            ],
        )


async def query_coverage(connection: AsyncConnection, texts: Sequence[str]) -> tuple[int, int]:
    """How many distinct query texts there are, and how many have the model's embedding."""
    shas = sorted({_sha(t) for t in texts})
    found = await connection.scalar(
        text(
            "SELECT count(*) FROM spa.rule_query_embedding "
            "WHERE model = :model AND text_sha256 = ANY(:shas)"
        ),
        {"model": EMBEDDING_MODEL, "shas": shas},
    )
    return len(shas), int(found or 0)


async def benchmark_inputs(
    connection: AsyncConnection,
    *,
    source: str,
    corpus_class: str,
    as_of: date,
    questions: Sequence[str],
    topics: Sequence[str],
) -> BenchmarkInputs:
    """The versions in force for the benchmark's eligibility and the model's coverage.

    Args:
        connection (AsyncConnection): A worker connection.
        source (str): The benchmark's source.
        corpus_class (str): Its class.
        as_of (date): Its date.
        questions (Sequence[str]): The benchmark questions.
        topics (Sequence[str]): The lookup's topic queries.

    Returns:
        BenchmarkInputs: Counts and version identities only.
    """
    rule = IN_FORCE.format(source=":source", cls=":corpus_class", on="CAST(:as_of AS date)")
    scope = {"source": source, "corpus_class": corpus_class, "as_of": as_of}
    versions = frozenset(
        (key, version, sha)
        for key, version, sha in await connection.execute(
            text(
                "SELECT v.rulebook_key, v.version, v.file_sha256 "
                f"FROM spa.rulebook b, spa.rule_version v WHERE {rule}"
            ),
            scope,
        )
    )
    clauses, embedded = (
        await connection.execute(
            text(
                "SELECT count(*), count(e.clause_id) FROM spa.rulebook b, spa.rule_version v "
                "JOIN spa.rule_clause c ON c.rulebook_key = v.rulebook_key "
                "AND c.version = v.version LEFT JOIN spa.rule_clause_embedding e "
                "ON e.rulebook_key = c.rulebook_key AND e.version = c.version "
                f"AND e.clause_id = c.clause_id AND e.model = :model WHERE {rule}"
            ),
            {**scope, "model": EMBEDDING_MODEL},
        )
    ).one()
    asked, asked_embedded = await query_coverage(connection, questions)
    named, named_embedded = await query_coverage(connection, topics)
    return BenchmarkInputs(versions, int(clauses), int(embedded), asked, asked_embedded,
                           named, named_embedded)  # fmt: skip


async def rank(
    connection: AsyncConnection,
    query: str,
    method: Method,
    *,
    source: str,
    corpus_class: str,
    as_of: date,
    limit: int,
    rrf_k: int = RRF_K,
) -> list[str]:
    """The benchmark's ranking: clause keys, best first, through :func:`ranking_sql`."""
    sql = ranking_sql(benchmark_eligible(), method, columns=BENCHMARK_COLUMNS, limit=":limit")
    rows = await connection.execute(
        text(sql),
        {
            "query": query, "query_sha256": _sha(query), "rrf_k": rrf_k, "source": source,
            "corpus_class": corpus_class, "as_of": as_of, "limit": limit,
        },
    )  # fmt: skip
    return [f"{key}/{clause_id}" for key, clause_id, _score, _rank in rows]


def _sha(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


REPLAY_FORMAT: Final = "spa-rule-embeddings/1"


def pack_vector(vector: Sequence[float]) -> str:
    """A vector as base64 little-endian float32, as the replay file stores it."""
    return base64.b64encode(struct.pack(f"<{len(vector)}f", *vector)).decode()


def unpack_vector(value: str) -> list[float]:
    """The vector a replay file stores (:func:`pack_vector`)."""
    raw = base64.b64decode(value, validate=True)
    if len(raw) != 4 * EMBEDDING_DIMENSIONS:
        raise ValueError("a stored embedding has the wrong size")
    return list(struct.unpack(f"<{EMBEDDING_DIMENSIONS}f", raw))


async def export_embeddings(connection: AsyncConnection) -> dict[str, Any]:
    """Every stored embedding of the current model, for an offline replay.

    Clauses are named by key and text digest and queries by digest: no clause text leaves,
    and a replay refuses a vector whose text has changed since.
    """
    clauses = await connection.execute(
        text(
            "SELECT e.rulebook_key, e.version, e.clause_id, c.text_sha256, e.embedding "
            "FROM spa.rule_clause_embedding e JOIN spa.rule_clause c USING "
            "(rulebook_key, version, clause_id) WHERE e.model = :model "
            'ORDER BY e.rulebook_key, e.version, e.clause_id COLLATE "C"'
        ),
        {"model": EMBEDDING_MODEL},
    )
    queries = await connection.execute(
        text(
            "SELECT text_sha256, query, embedding FROM spa.rule_query_embedding "
            "WHERE model = :model ORDER BY text_sha256"
        ),
        {"model": EMBEDDING_MODEL},
    )
    return {
        "format": REPLAY_FORMAT,
        "model": EMBEDDING_MODEL,
        "clauses": [
            {
                "rulebook_key": k,
                "version": v,
                "clause_id": c,
                "text_sha256": sha,
                "embedding": pack_vector(e),
            }
            for k, v, c, sha, e in clauses
        ],
        "queries": [
            {"text_sha256": sha, "query": q, "embedding": pack_vector(e)} for sha, q, e in queries
        ],
    }


async def import_embeddings(connection: AsyncConnection, replay: Mapping[str, Any]) -> int:
    """Store a replay file's embeddings for the loaded clauses they still match.

    Raises:
        ValueError: For another format or model, a clause that isn't loaded or whose text
            changed, or a query whose digest isn't its text's.
    """
    if replay.get("format") != REPLAY_FORMAT or replay.get("model") != EMBEDDING_MODEL:
        raise ValueError("not a replay file for this model")
    loaded = {
        (k, v, c): sha
        for k, v, c, sha in await connection.execute(
            text("SELECT rulebook_key, version, clause_id, text_sha256 FROM spa.rule_clause")
        )
    }
    pending: list[Pending] = []
    vectors: list[list[float]] = []
    for row in replay["clauses"]:
        key = (row["rulebook_key"], row["version"], row["clause_id"])
        if loaded.get(key) != row["text_sha256"]:
            raise ValueError("a replayed clause isn't loaded with the same text")
        pending.append(Pending(*key, "", row["text_sha256"]))
        vectors.append(unpack_vector(row["embedding"]))
    for row in replay["queries"]:
        if _sha(row["query"]) != row["text_sha256"]:
            raise ValueError("a replayed query doesn't match its digest")
        pending.append(Pending(None, None, None, row["query"], row["text_sha256"]))
        vectors.append(unpack_vector(row["embedding"]))
    await store_embeddings(connection, pending, vectors)
    return len(pending)
