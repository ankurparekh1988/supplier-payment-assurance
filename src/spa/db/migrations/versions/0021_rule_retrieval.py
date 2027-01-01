"""Procedure rulebooks, their embeddings, and the agent's rule lookup (SPA-21).

Revision ID: 0021
Revises: 0020

Rulebooks are shared reference data, like the sanctions list: no tenant column, no tenant
data, inserted by the worker and never changed. ``rulebook`` names one rulebook, the
payment source it governs and its corpus class; ``rule_version`` each dated version, with
the hash of the file it was loaded from; ``rule_clause`` each clause, with its full-text
vector. Embeddings are plain ``real[]`` arrays of the configured dimension, finite and not
all zero, one per clause or query and model; similarity is exact cosine in SQL.

``agent_rule`` is a barrier view for the agent role, like migration 0014's: for the pinned
case's payments only, the clauses of each rulebook whose source and class are the
payment's own, in the version in force on the payment's date. Ranking runs over its rows,
so nothing ineligible is ever ranked. ``evidence_registration`` accepts ``clause`` rows.
"""

from alembic import op

from spa.app.ai import EMBEDDING_DIMENSIONS
from spa.db.agent_sql import QUERY_VIEW, RULE_OWNER_READS, RULE_VIEWS, rule_view

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None

SHA = "text NOT NULL CHECK ({0} ~ '^[0-9a-f]{{64}}$')"
CLASSES = "('SYNTHETIC', 'PUBLISHED')"
LINE = "text NOT NULL CHECK (char_length({0}) BETWEEN 1 AND {1})"
EMBEDDING = (
    "real[] NOT NULL CHECK (array_ndims(embedding) = 1 "
    f"AND cardinality(embedding) = {EMBEDDING_DIMENSIONS} "
    "AND array_position(embedding, NULL) IS NULL "
    "AND spa.embedding_norm(embedding) > 0 "
    "AND spa.embedding_norm(embedding) < 'Infinity'::float8)"
)
"""One vector: the configured dimension, no nulls, finite and not all zero (NaN sorts
above infinity, so it fails the upper bound)."""

FUNCTIONS = [
    """CREATE FUNCTION spa.embedding_norm(v real[]) RETURNS double precision
        LANGUAGE sql IMMUTABLE STRICT PARALLEL SAFE
        SET search_path = pg_catalog, pg_temp
        AS $$ SELECT sqrt(sum(x::float8 * x::float8)) FROM unnest(v) AS t(x) $$""",
    "REVOKE ALL ON FUNCTION spa.embedding_norm(real[]) FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION spa.embedding_norm(real[]) TO spa_worker",
]

TABLES = [
    f"""CREATE TABLE spa.rulebook (
        key text PRIMARY KEY CHECK (key ~ '^[a-z0-9][a-z0-9-]{{0,63}}$'),
        publisher {LINE.format("publisher", 500)},
        title {LINE.format("title", 500)},
        applies_source text NOT NULL CHECK (applies_source ~ '^[a-z][a-z0-9-]{{0,31}}$'),
        corpus_class text NOT NULL CHECK (corpus_class IN {CLASSES}),
        licence text NOT NULL,
        licence_url text,
        attribution {LINE.format("attribution", 1000)},
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        -- Published text only under its open licence; synthetic text always labelled fictional.
        CHECK ((corpus_class = 'PUBLISHED') = (licence = 'OGL-UK-3.0'
            AND licence_url IS NOT NULL AND licence_url LIKE 'https://%')),
        CHECK ((corpus_class = 'SYNTHETIC') = (licence = 'synthetic' AND licence_url IS NULL
            AND publisher LIKE '%(fictional)'))
    )""",
    f"""CREATE TABLE spa.rule_version (
        rulebook_key text NOT NULL REFERENCES spa.rulebook (key),
        version integer NOT NULL CHECK (version >= 1),
        version_label {LINE.format("version_label", 64)},
        effective_from date NOT NULL,
        file_sha256 {SHA.format("file_sha256")} UNIQUE,
        source jsonb NOT NULL,
        loaded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (rulebook_key, version),
        -- Two versions never take effect on the same day.
        UNIQUE (rulebook_key, effective_from)
    )""",
    f"""CREATE TABLE spa.rule_clause (
        rulebook_key text NOT NULL,
        version integer NOT NULL,
        clause_id text NOT NULL CHECK (clause_id ~ '^[A-Za-z0-9][A-Za-z0-9().:'' -]{{0,63}}$'),
        ordinal integer NOT NULL CHECK (ordinal >= 1),
        heading {LINE.format("heading", 500)},
        body {LINE.format("body", 20000)},
        text_sha256 {SHA.format("text_sha256")},
        page integer CHECK (page >= 1),
        tsv tsvector GENERATED ALWAYS AS (
            setweight(to_tsvector('english', heading), 'A')
            || setweight(to_tsvector('english', body), 'B')) STORED,
        PRIMARY KEY (rulebook_key, version, clause_id),
        UNIQUE (rulebook_key, version, ordinal),
        FOREIGN KEY (rulebook_key, version) REFERENCES spa.rule_version (rulebook_key, version)
    )""",
    "CREATE INDEX rule_clause_tsv ON spa.rule_clause USING gin (tsv)",
    f"""CREATE TABLE spa.rule_clause_embedding (
        rulebook_key text NOT NULL,
        version integer NOT NULL,
        clause_id text NOT NULL,
        model {LINE.format("model", 64)},
        embedding {EMBEDDING},
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (rulebook_key, version, clause_id, model),
        FOREIGN KEY (rulebook_key, version, clause_id)
            REFERENCES spa.rule_clause (rulebook_key, version, clause_id)
    )""",
    f"""CREATE TABLE spa.rule_query_embedding (
        text_sha256 {SHA.format("text_sha256")},
        model {LINE.format("model", 64)},
        query {LINE.format("query", 2000)},
        embedding {EMBEDDING},
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (text_sha256, model)
    )""",
]
_TABLES = ("rulebook", "rule_version", "rule_clause", "rule_clause_embedding",
           "rule_query_embedding")  # fmt: skip

INSERTS = {
    "rulebook": (
        "key, publisher, title, applies_source, corpus_class, licence, licence_url, attribution"
    ),
    "rule_version": "rulebook_key, version, version_label, effective_from, file_sha256, source",
    "rule_clause": "rulebook_key, version, clause_id, ordinal, heading, body, text_sha256, page",
    "rule_clause_embedding": "rulebook_key, version, clause_id, model, embedding",
    "rule_query_embedding": "text_sha256, model, query, embedding",
}

GRANTS = [
    *(f"GRANT SELECT, INSERT ({cols}) ON spa.{t} TO spa_worker" for t, cols in INSERTS.items()),
    *(
        f"GRANT SELECT ({cols}) ON spa.{t} TO spa_view_owner"
        for t, cols in RULE_OWNER_READS.items()
    ),
]


def _immutable(name: str) -> list[str]:
    return [
        f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON spa.{name} "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        f"CREATE TRIGGER {name}_no_truncate BEFORE TRUNCATE ON spa.{name} "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]


def _kinds(kinds: str) -> list[str]:
    name = "evidence_registration_kind_check"
    return [
        f"ALTER TABLE spa.evidence_registration DROP CONSTRAINT {name}",
        f"ALTER TABLE spa.evidence_registration ADD CONSTRAINT {name} CHECK (kind IN ({kinds}))",
    ]


VIEW = [
    rule_view(),
    QUERY_VIEW,
    # Grant while the migrator still owns them, then hand them to their NOLOGIN owner (the
    # 0014 order): after the hand-over the migrator can no longer grant on them.
    *(f"GRANT SELECT ON spa.{v} TO spa_agent_ro" for v in RULE_VIEWS),
    "GRANT CREATE ON SCHEMA spa TO spa_view_owner",
    *(f"ALTER VIEW spa.{v} OWNER TO spa_view_owner" for v in RULE_VIEWS),
    "REVOKE CREATE ON SCHEMA spa FROM spa_view_owner",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the rulebook tables, their guards and grants, the rule view and the clause kind."""
    immutable = [s for name in _TABLES for s in _immutable(name)]
    _execute([*FUNCTIONS, *TABLES, *immutable, *GRANTS, *VIEW,
              *_kinds("'case', 'member', 'flag', 'clause'")])  # fmt: skip


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse if any rule or clause evidence exists."""
    _execute(
        [
            *(
                f"ALTER TABLE spa.{t} ADD CONSTRAINT {t}_downgrade_refused CHECK (false)"
                for t in _TABLES
            ),
            *_kinds("'case', 'member', 'flag'"),
            # Only the owner can drop its views; the migrator enters it briefly.
            "SET ROLE spa_view_owner",
            *(f"DROP VIEW spa.{v}" for v in RULE_VIEWS),
            "RESET ROLE",
            *(f"DROP TABLE spa.{t}" for t in reversed(_TABLES)),
            "DROP FUNCTION spa.embedding_norm(real[])",
        ]
    )
