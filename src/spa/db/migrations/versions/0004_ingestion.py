"""Ingestion: import runs, source manifests and private raw staging.

Revision ID: 0004
Revises: 0003

One monthly source file is the unit. ``import_run`` records every attempt and what it
observed; ``source_manifest`` records each distinct version of a file (the same bytes
for the same tenant, source and period are one version); ``raw_row`` holds that
version's records exactly as published, for at most 168 hours after staging. All three
are tenant tables under forced row-level security, reachable by the worker alone.

Database time decides ``started_at``, ``staged_at`` and the deletion deadline, and the
triggers keep a finished run, and a manifest's provenance, from being changed later.
Each manifest state carries exactly its own evidence, and verification evidence can't
change once written. Raw rows can be added only by the run staging their version,
while it is still running; nothing can be added to a version once that run has finished.
These are the schema's rules for the worker's own code, not isolation from a hostile
worker, which holds direct table grants.
"""

from alembic import op

from spa.db.rls import forced_rls, tenant_policy

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None

TABLES = ("spa.import_run", "spa.source_manifest", "spa.raw_row")

_SOURCE = "source text NOT NULL CHECK (source ~ '^[a-z][a-z0-9-]{0,31}$')"
_PERIOD = "period date NOT NULL CHECK (period = date_trunc('month', period)::date)"
_SHA = "~ '^[0-9a-f]{64}$'"
_SUCCESS = "('STAGED_NEW_VERSION', 'SAME_VERSION', 'NOT_MODIFIED')"

SCHEMA = [
    f"""CREATE TABLE spa.import_run (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        {_SOURCE},
        {_PERIOD},
        force_fetch boolean NOT NULL,
        started_at timestamptz NOT NULL DEFAULT now(),
        deadline_at timestamptz NOT NULL,
        finished_at timestamptz,
        outcome text NOT NULL DEFAULT 'RUNNING' CHECK (outcome IN
            ('RUNNING', 'STAGED_NEW_VERSION', 'SAME_VERSION', 'NOT_MODIFIED', 'FAILED')),
        reason text CHECK (reason ~ '^[a-z][a-z0-9_]{{0,63}}$'),
        manifest_id uuid,
        observed_url text CHECK (char_length(observed_url) <= 2048),
        observed_status smallint CHECK (observed_status BETWEEN 100 AND 599),
        observed_etag text CHECK (char_length(observed_etag) <= 256),
        observed_last_modified text CHECK (char_length(observed_last_modified) <= 64),
        observed_sha256 text CHECK (observed_sha256 {_SHA}),
        UNIQUE (tenant_id, id),
        UNIQUE (tenant_id, id, source, period),
        CHECK (deadline_at > started_at AND deadline_at - started_at <= interval '1 hour'),
        CHECK ((outcome = 'RUNNING') = (finished_at IS NULL)),
        CHECK (finished_at IS NULL OR finished_at >= started_at),
        CHECK (outcome <> 'RUNNING' OR (reason IS NULL AND manifest_id IS NULL)),
        CHECK (outcome <> 'FAILED' OR (reason IS NOT NULL AND manifest_id IS NULL)),
        CHECK (outcome NOT IN {_SUCCESS} OR (reason IS NULL AND manifest_id IS NOT NULL))
    )""",
    # Unfinished runs per period: the start step looks for stale ones.
    "CREATE INDEX import_run_running ON spa.import_run (tenant_id, source, period) "
    "WHERE outcome = 'RUNNING'",
    "CREATE INDEX import_run_latest ON spa.import_run (tenant_id, source, period, finished_at) "
    f"WHERE outcome IN {_SUCCESS}",
    f"""CREATE TABLE spa.source_manifest (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        {_SOURCE},
        {_PERIOD},
        version integer NOT NULL CHECK (version > 0),
        origin_run_id uuid NOT NULL,
        resource_name text NOT NULL CHECK (char_length(resource_name) BETWEEN 1 AND 200),
        resource_url text NOT NULL CHECK (char_length(resource_url) BETWEEN 1 AND 2048),
        effective_url text NOT NULL CHECK (char_length(effective_url) BETWEEN 1 AND 2048),
        fetched_at timestamptz NOT NULL,
        etag text CHECK (char_length(etag) <= 256),
        last_modified text CHECK (char_length(last_modified) <= 64),
        sha256 text NOT NULL CHECK (sha256 {_SHA}),
        byte_size integer NOT NULL CHECK (byte_size BETWEEN 1 AND 33554432),
        encoding text NOT NULL CHECK (encoding IN ('utf-8', 'windows-1252')),
        header_fingerprint text NOT NULL CHECK (header_fingerprint {_SHA}),
        raw_header_fingerprint text NOT NULL CHECK (raw_header_fingerprint {_SHA}),
        adapter_version text NOT NULL
            CHECK (adapter_version ~ '^[a-z][a-z0-9-]{{0,31}}/[0-9]{{1,6}}$'),
        licence text NOT NULL CHECK (char_length(licence) BETWEEN 1 AND 64),
        licence_evidence_url text NOT NULL
            CHECK (char_length(licence_evidence_url) BETWEEN 1 AND 2048),
        attribution text NOT NULL CHECK (char_length(attribution) BETWEEN 1 AND 500),
        publisher_statement text NOT NULL
            CHECK (char_length(publisher_statement) BETWEEN 1 AND 1000),
        rows_read integer NOT NULL CHECK (rows_read BETWEEN 0 AND 100000),
        rows_staged integer NOT NULL,
        rows_normalized integer CHECK (rows_normalized >= 0),
        rows_rejected integer CHECK (rows_rejected >= 0),
        status text NOT NULL DEFAULT 'STAGED'
            CHECK (status IN ('STAGED', 'VERIFIED', 'RAW_DELETED')),
        staged_at timestamptz NOT NULL DEFAULT now(),
        raw_delete_by timestamptz NOT NULL,
        verified_at timestamptz,
        raw_disposition text CHECK (raw_disposition IN ('VERIFIED_DELETED', 'EXPIRED_UNVERIFIED')),
        raw_deleted_at timestamptz,
        raw_deleted_rows integer CHECK (raw_deleted_rows >= 0),
        UNIQUE (tenant_id, id),
        UNIQUE (tenant_id, id, source, period),
        UNIQUE (tenant_id, source, period, sha256),
        UNIQUE (tenant_id, source, period, version),
        FOREIGN KEY (tenant_id, origin_run_id, source, period)
            REFERENCES spa.import_run (tenant_id, id, source, period),
        CHECK (rows_staged = rows_read),
        -- Exactly 168 hours, whatever the time zone or daylight saving.
        CHECK (extract(epoch FROM raw_delete_by - staged_at) = 604800),
        -- Verification evidence is all or nothing, reconciles to the rows staged, and
        -- falls inside the staging window.
        CHECK ((verified_at IS NULL) = (rows_normalized IS NULL)
               AND (verified_at IS NULL) = (rows_rejected IS NULL)),
        CHECK (verified_at IS NULL
               OR (rows_normalized + rows_rejected = rows_staged
                   AND verified_at >= staged_at AND verified_at < raw_delete_by)),
        CHECK (status <> 'STAGED' OR verified_at IS NULL),
        CHECK (status <> 'VERIFIED' OR verified_at IS NOT NULL),
        CHECK ((status = 'RAW_DELETED') = (raw_disposition IS NOT NULL)),
        CHECK ((raw_disposition IS NULL) = (raw_deleted_at IS NULL)),
        CHECK ((raw_disposition IS NULL) = (raw_deleted_rows IS NULL)),
        CHECK (raw_deleted_rows IS NULL OR raw_deleted_rows = rows_staged),
        CHECK (raw_disposition IS DISTINCT FROM 'VERIFIED_DELETED'
               OR (verified_at IS NOT NULL AND raw_deleted_at >= verified_at)),
        CHECK (raw_disposition IS DISTINCT FROM 'EXPIRED_UNVERIFIED'
               OR (verified_at IS NULL AND raw_deleted_at >= raw_delete_by))
    )""",
    "ALTER TABLE spa.import_run ADD CONSTRAINT import_run_manifest "
    "FOREIGN KEY (tenant_id, manifest_id, source, period) "
    "REFERENCES spa.source_manifest (tenant_id, id, source, period)",
    "CREATE INDEX source_manifest_staged ON spa.source_manifest (tenant_id, raw_delete_by) "
    "WHERE status <> 'RAW_DELETED'",
    # Records exactly as published: no type conversion, trimming or filtering here.
    """CREATE TABLE spa.raw_row (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        manifest_id uuid NOT NULL,
        record_number integer NOT NULL CHECK (record_number BETWEEN 1 AND 100000),
        line_number integer NOT NULL CHECK (line_number > record_number),
        -- A flat array (an empty record has no dimensions); field length is checked by
        -- the insert guard below.
        fields text[] NOT NULL CHECK (cardinality(fields) <= 64
                                      AND array_ndims(fields) = 1
                                      AND array_lower(fields, 1) = 1
                                      AND array_position(fields, NULL) IS NULL),
        PRIMARY KEY (tenant_id, manifest_id, record_number),
        FOREIGN KEY (tenant_id, manifest_id) REFERENCES spa.source_manifest (tenant_id, id)
    )""",
    # A finished run is a record: nothing about it changes afterwards.
    """CREATE FUNCTION spa.guard_import_run() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF OLD.outcome <> 'RUNNING' THEN
                RAISE EXCEPTION 'import_run % is finished', OLD.id;
            END IF;
            RETURN NEW;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_import_run() FROM PUBLIC",
    "CREATE TRIGGER import_run_finished BEFORE UPDATE ON spa.import_run "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_import_run()",
    # Status only moves forward: STAGED -> VERIFIED -> RAW_DELETED, or STAGED -> RAW_DELETED
    # as expired. Verification happens before the deadline and its evidence is then fixed;
    # a version is marked deleted only once it holds no rows.
    """CREATE FUNCTION spa.guard_source_manifest() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF OLD.status = 'RAW_DELETED'
               OR (OLD.status = 'VERIFIED' AND NEW.status = 'STAGED') THEN
                RAISE EXCEPTION 'source_manifest % can''t go from % to %',
                    OLD.id, OLD.status, NEW.status;
            END IF;
            IF OLD.status = 'VERIFIED'
               AND (NEW.verified_at, NEW.rows_normalized, NEW.rows_rejected)
                   IS DISTINCT FROM (OLD.verified_at, OLD.rows_normalized, OLD.rows_rejected) THEN
                RAISE EXCEPTION 'source_manifest % verification is final', OLD.id;
            END IF;
            IF OLD.status = 'STAGED' AND NEW.status = 'VERIFIED'
               AND clock_timestamp() >= OLD.raw_delete_by THEN
                RAISE EXCEPTION 'source_manifest % expired before verification', OLD.id;
            END IF;
            IF NEW.raw_disposition = 'VERIFIED_DELETED' AND OLD.status <> 'VERIFIED' THEN
                RAISE EXCEPTION 'source_manifest % wasn''t verified', OLD.id;
            END IF;
            IF NEW.status = 'RAW_DELETED' AND EXISTS (
                SELECT 1 FROM spa.raw_row r
                 WHERE r.tenant_id = OLD.tenant_id AND r.manifest_id = OLD.id) THEN
                RAISE EXCEPTION 'source_manifest % still holds rows', OLD.id;
            END IF;
            RETURN NEW;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_source_manifest() FROM PUBLIC",
    "CREATE TRIGGER source_manifest_forward BEFORE UPDATE ON spa.source_manifest "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_source_manifest()",
    # Rows join a version only inside the transaction that stages it: the version is
    # STAGED, within its deadline, and its origin run is still RUNNING (it finishes in
    # that same transaction). So a finished, expired or deleted version gains nothing.
    # Once per insert statement, over the statement's rows.
    """CREATE FUNCTION spa.guard_raw_row() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM (SELECT DISTINCT tenant_id, manifest_id FROM added) AS a
                  LEFT JOIN spa.source_manifest m
                    ON m.tenant_id = a.tenant_id AND m.id = a.manifest_id
                  LEFT JOIN spa.import_run r
                    ON r.tenant_id = m.tenant_id AND r.id = m.origin_run_id
                 WHERE m.id IS NULL OR m.status <> 'STAGED'
                    OR r.outcome IS DISTINCT FROM 'RUNNING'
                    OR clock_timestamp() >= m.raw_delete_by) THEN
                RAISE EXCEPTION 'raw rows can only be added by the run staging their version';
            END IF;
            IF EXISTS (SELECT 1 FROM added a, unnest(a.fields) AS v
                        WHERE char_length(v) > 2000) THEN
                RAISE EXCEPTION 'a raw field is longer than 2000 characters';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_raw_row() FROM PUBLIC",
    "CREATE TRIGGER raw_row_staging AFTER INSERT ON spa.raw_row "
    "REFERENCING NEW TABLE AS added FOR EACH STATEMENT EXECUTE FUNCTION spa.guard_raw_row()",
]

RUN_INSERT = "id, tenant_id, source, period, force_fetch, deadline_at"
RUN_UPDATE = (
    "finished_at, outcome, reason, manifest_id, observed_url, observed_status, observed_etag, "
    "observed_last_modified, observed_sha256"
)
MANIFEST_INSERT = (
    "id, tenant_id, source, period, version, origin_run_id, resource_name, resource_url, "
    "effective_url, fetched_at, etag, last_modified, sha256, byte_size, encoding, "
    "header_fingerprint, "
    "raw_header_fingerprint, adapter_version, licence, licence_evidence_url, attribution, "
    "publisher_statement, rows_read, rows_staged, raw_delete_by"
)
MANIFEST_UPDATE = (
    "status, verified_at, rows_normalized, rows_rejected, raw_disposition, raw_deleted_at, "
    "raw_deleted_rows"
)

GRANTS = [
    # The worker alone: no API, auditor, dispatcher or scanner access.
    "GRANT SELECT ON spa.import_run, spa.source_manifest TO spa_worker",
    f"GRANT INSERT ({RUN_INSERT}), UPDATE ({RUN_UPDATE}) ON spa.import_run TO spa_worker",
    f"GRANT INSERT ({MANIFEST_INSERT}), UPDATE ({MANIFEST_UPDATE}) ON spa.source_manifest "
    "TO spa_worker",
    "GRANT SELECT, INSERT, DELETE ON spa.raw_row TO spa_worker",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Create the tables, their row-level security, triggers and grants."""
    security: list[str] = []
    for table in TABLES:
        security += [*forced_rls(table), tenant_policy(table)]
    _execute([*SCHEMA, *security, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added."""
    _execute(
        [
            "DROP TABLE spa.raw_row",
            "ALTER TABLE spa.import_run DROP CONSTRAINT import_run_manifest",
            "DROP TABLE spa.source_manifest",
            "DROP TABLE spa.import_run",
            "DROP FUNCTION spa.guard_raw_row()",
            "DROP FUNCTION spa.guard_source_manifest()",
            "DROP FUNCTION spa.guard_import_run()",
        ]
    )
