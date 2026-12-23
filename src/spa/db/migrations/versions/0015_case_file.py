"""The case file: the runner's binding and outcome, its evidence, and the cited draft.

Revision ID: 0015
Revises: 0014

``agent_run`` holds one run's binding (immutable) and the runner's own outcome (written
once). ``evidence_registration`` keeps every row a run released, insert-only, with its
text as digests. ``case_file_draft`` holds the server-rendered draft: ``PENDING`` until
the transaction that finishes the investigation ``DRAFTED`` publishes it, once. All three
inherit the investigation's tenant, case, revision and class through composite keys and
follow the tenant template. The worker writes them; the app reads only published drafts,
and only for the requesting analyst; the agent role reads nothing. A populated database
upgrades without touching a row.
"""

from alembic import op

from spa.db.rls import classification_column, classification_policy, forced_rls, tenant_policy

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None

CODE = "^[a-z][a-z0-9_]{0,63}$"
DIGEST = "^[0-9a-f]{64}$"
MEMBER_ONLY = (
    "CREATE POLICY case_member_only ON spa.{t} AS RESTRICTIVE FOR ALL "
    "TO PUBLIC USING (current_setting('app.auth_mode', true) IN ('member', 'service')) "
    "WITH CHECK (current_setting('app.auth_mode', true) IN ('member', 'service'))"
)
RUN_KEY = "tenant_id, run_id, investigation_id, case_id, revision_no, restricted_class"
OUTCOME = (
    "runner_outcome, outcome_code, failure_codes, model, model_calls, tool_calls, "
    "prompt_tokens, completion_tokens, reasoning_tokens, reserved_micro, settled_micro, "
    "latency_ms, generated_at"
)
"""The runner's outcome columns: everything ``agent_run`` lets change, and only once."""

TABLES = [
    f"""CREATE TABLE spa.agent_run (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        investigation_id uuid NOT NULL,
        run_no integer NOT NULL CHECK (run_no >= 1),
        attempt smallint NOT NULL CHECK (attempt BETWEEN 0 AND 2),
        run_id uuid NOT NULL,
        case_id uuid NOT NULL,
        revision_no integer NOT NULL CHECK (revision_no >= 1),
        requester_directory uuid NOT NULL,
        requester_oid uuid NOT NULL,
        case_status text NOT NULL CHECK (case_status IN ('REVIEW_REQUIRED', 'INCOMPLETE')),
        case_version integer NOT NULL CHECK (case_version >= 1),
        build_id uuid NOT NULL,
        build_generation bigint NOT NULL CHECK (build_generation > 0),
        ledger_generation integer NOT NULL CHECK (ledger_generation >= 0),
        approval_digest text NOT NULL CHECK (approval_digest ~ '{DIGEST}'),
        prompt_version text NOT NULL CHECK (prompt_version ~ '^[a-z0-9-]{{1,48}}/[0-9]{{1,4}}$'),
        deployment text NOT NULL CHECK (length(deployment) BETWEEN 1 AND 64),
        {classification_column()},
        runner_outcome text CHECK (runner_outcome ~ '{CODE}'),
        outcome_code text CHECK (outcome_code ~ '{CODE}'),
        failure_codes text[] CHECK (cardinality(failure_codes) <= 16),
        model text CHECK (length(model) <= 64),
        model_calls smallint CHECK (model_calls BETWEEN 0 AND 8),
        tool_calls smallint CHECK (tool_calls BETWEEN 0 AND 12),
        prompt_tokens integer CHECK (prompt_tokens >= 0),
        completion_tokens integer CHECK (completion_tokens >= 0),
        reasoning_tokens integer CHECK (reasoning_tokens >= 0),
        reserved_micro bigint CHECK (reserved_micro >= 0),
        settled_micro bigint CHECK (settled_micro >= 0),
        latency_ms integer CHECK (latency_ms >= 0),
        generated_at timestamptz,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        CHECK (restricted_class = 'STANDARD'),
        PRIMARY KEY (tenant_id, investigation_id, run_no, attempt),
        UNIQUE (tenant_id, run_id),
        UNIQUE ({RUN_KEY}),
        -- One approval starts one run, in any execution.
        UNIQUE (tenant_id, approval_digest),
        FOREIGN KEY (tenant_id, investigation_id, case_id, restricted_class)
            REFERENCES spa.investigation (tenant_id, id, case_id, restricted_class)
    )""",
    f"""CREATE TABLE spa.evidence_registration (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        run_id uuid NOT NULL,
        evidence_id text NOT NULL CHECK (evidence_id ~ '^ev1:[0-9a-f]{{64}}$'),
        investigation_id uuid NOT NULL,
        case_id uuid NOT NULL,
        revision_no integer NOT NULL,
        kind text NOT NULL CHECK (kind IN ('case', 'member', 'flag')),
        request_nos smallint[] NOT NULL CHECK (cardinality(request_nos) BETWEEN 1 AND 8),
        source_binding jsonb NOT NULL,
        fields jsonb NOT NULL,
        text_digests jsonb NOT NULL,
        provenance text NOT NULL CHECK (provenance ~ '^[A-Z_]{{1,16}}$'),
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        PRIMARY KEY (tenant_id, run_id, evidence_id),
        FOREIGN KEY ({RUN_KEY}) REFERENCES spa.agent_run ({RUN_KEY})
    )""",
    f"""CREATE TABLE spa.case_file_draft (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        run_id uuid NOT NULL,
        investigation_id uuid NOT NULL,
        case_id uuid NOT NULL,
        revision_no integer NOT NULL,
        status text NOT NULL CHECK (status IN ('PENDING', 'PUBLISHED')),
        published_at timestamptz,
        requester_directory uuid NOT NULL,
        requester_oid uuid NOT NULL,
        assessment text NOT NULL
            CHECK (assessment IN ('possible_duplicate', 'likely_legitimate', 'undetermined')),
        claims jsonb NOT NULL,
        reasoning jsonb NOT NULL,
        missing jsonb NOT NULL,
        next_steps jsonb NOT NULL,
        limitations jsonb NOT NULL,
        model text NOT NULL CHECK (length(model) BETWEEN 1 AND 64),
        prompt_version text NOT NULL CHECK (length(prompt_version) BETWEEN 1 AND 53),
        generated_at timestamptz NOT NULL,
        build_id uuid NOT NULL,
        case_version integer NOT NULL CHECK (case_version >= 1),
        draft jsonb NOT NULL,
        manifest jsonb NOT NULL,
        candidate_digest text NOT NULL CHECK (candidate_digest ~ '{DIGEST}'),
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        CHECK ((status = 'PUBLISHED') = (published_at IS NOT NULL)),
        PRIMARY KEY (tenant_id, run_id),
        FOREIGN KEY ({RUN_KEY}) REFERENCES spa.agent_run ({RUN_KEY})
    )""",
    # The outcome is set once, and nothing else on the row ever changes.
    f"""CREATE FUNCTION spa.agent_run_outcome_once() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF OLD.runner_outcome IS NOT NULL OR NEW.runner_outcome IS NULL
               OR (to_jsonb(NEW) - '{{{OUTCOME.replace(" ", "")}}}'::text[])
                  IS DISTINCT FROM (to_jsonb(OLD) - '{{{OUTCOME.replace(" ", "")}}}'::text[])
            THEN
                RAISE EXCEPTION 'agent_run outcome is written once';
            END IF;
            RETURN NEW;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.agent_run_outcome_once() FROM PUBLIC",
    # A draft is published once, and nothing else on it ever changes.
    """CREATE FUNCTION spa.case_file_draft_publish_once() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF OLD.status <> 'PENDING' OR NEW.status <> 'PUBLISHED'
               OR (to_jsonb(NEW) - '{status,published_at}'::text[])
                  IS DISTINCT FROM (to_jsonb(OLD) - '{status,published_at}'::text[])
            THEN
                RAISE EXCEPTION 'case_file_draft is published once';
            END IF;
            RETURN NEW;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.case_file_draft_publish_once() FROM PUBLIC",
    "CREATE TRIGGER agent_run_outcome_once BEFORE UPDATE ON spa.agent_run "
    "FOR EACH ROW EXECUTE FUNCTION spa.agent_run_outcome_once()",
    "CREATE TRIGGER case_file_draft_publish_once BEFORE UPDATE ON spa.case_file_draft "
    "FOR EACH ROW EXECUTE FUNCTION spa.case_file_draft_publish_once()",
    "CREATE TRIGGER evidence_registration_immutable BEFORE UPDATE ON spa.evidence_registration "
    "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
    *(
        statement
        for table in ("agent_run", "evidence_registration", "case_file_draft")
        for statement in (
            f"CREATE TRIGGER {table}_no_delete BEFORE DELETE ON spa.{table} "
            "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
            f"CREATE TRIGGER {table}_no_truncate BEFORE TRUNCATE ON spa.{table} "
            "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
        )
    ),
]

# The app reads a published draft only, and only as the analyst who requested it.
APP_DRAFT_POLICY = (
    "CREATE POLICY draft_requester_only ON spa.case_file_draft AS RESTRICTIVE FOR SELECT "
    "TO spa_app USING (status = 'PUBLISHED' "
    "AND requester_directory = NULLIF(current_setting('app.auth_tid', true), '')::uuid "
    "AND requester_oid = NULLIF(current_setting('app.auth_oid', true), '')::uuid)"
)

SECURITY = [
    *(
        statement
        for table in ("agent_run", "evidence_registration", "case_file_draft")
        for statement in (
            *forced_rls(f"spa.{table}"),
            tenant_policy(f"spa.{table}"),
            MEMBER_ONLY.format(t=table),
            classification_policy(f"spa.{table}"),
        )
    ),
    APP_DRAFT_POLICY,
]

WORKER_RUN_READ = (
    "tenant_id, run_id, investigation_id, case_id, revision_no, restricted_class, run_no, "
    "attempt, requester_directory, requester_oid, case_status, case_version, build_id, "
    "build_generation, approval_digest, runner_outcome"
)
WORKER_DRAFT_READ = (
    "tenant_id, run_id, status, revision_no, case_version, build_id, candidate_digest"
)
APP_DRAFT_READ = (
    "tenant_id, run_id, status, requester_directory, requester_oid, assessment, claims, "
    "reasoning, missing, next_steps, limitations, model, prompt_version, generated_at, "
    "revision_no, build_id, case_version"
)
"""The lookup and policy columns, then the published projection; never the private ones."""

GRANTS = [
    "GRANT INSERT ON spa.agent_run, spa.evidence_registration, spa.case_file_draft TO spa_worker",
    f"GRANT SELECT ({WORKER_RUN_READ}) ON spa.agent_run TO spa_worker",
    f"GRANT UPDATE ({OUTCOME}) ON spa.agent_run TO spa_worker",
    "GRANT SELECT (tenant_id, run_id, evidence_id) ON spa.evidence_registration TO spa_worker",
    f"GRANT SELECT ({WORKER_DRAFT_READ}) ON spa.case_file_draft TO spa_worker",
    "GRANT UPDATE (status, published_at) ON spa.case_file_draft TO spa_worker",
    f"GRANT SELECT ({APP_DRAFT_READ}) ON spa.case_file_draft TO spa_app",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the three tables, their triggers, policies and grants."""
    _execute([*TABLES, *SECURITY, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse while any run is recorded."""
    _execute(
        [
            # Refuses while the table holds a row, and the whole downgrade rolls back.
            "ALTER TABLE spa.agent_run ADD CONSTRAINT agent_run_downgrade_refused CHECK (false)",
            "DROP TABLE spa.case_file_draft, spa.evidence_registration, spa.agent_run",
            "DROP FUNCTION spa.case_file_draft_publish_once()",
            "DROP FUNCTION spa.agent_run_outcome_once()",
        ]
    )
