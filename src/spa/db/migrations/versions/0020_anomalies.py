"""Payment anomaly runs, flags, cases and human decisions (SPA-16).

Revision ID: 0020
Revises: 0019

An **anomaly run** evaluates one target version under ``anom/1``, pinned to a sealed
duplicate run, the scope slots it read and the company evidence it used. A run is
written, flagged and applied to its cases in one transaction, so a committed run is
sealed; runs and flags are insert-only.

An **anomaly case** holds one flagged payment. The worker creates it, moves its head
run, gives it a new version or supersedes it; a person moves it only by a decision
recorded for its current version.

``spa.anomaly_evidence_state()`` follows ``spa.case_evidence_state()``: a fixed-body
function owned by the NOLOGIN ``spa_case_currency`` role, with read-only column grants
and tenant policies. It returns each target's latest run, ``CURRENT`` only while every
pin still holds: the recorded scope slots (the target among them) are unchanged, the
pinned duplicate run is still the target's latest sealed one, and no company link or
check in the tenant is newer than the run's company watermark. A decision is refused
unless its case's head run is ``CURRENT``.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

from alembic import op

from spa.db.rls import forced_rls, tenant_policy

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None

# The frozen anom/1 (spa.domain.anomalies.EXPECTED_FINGERPRINT); a new rule is a new
# migration.
FINGERPRINT = "3afe4828df5acec479027862477f5c34aab20c7ecd42ad4d7c90dd90bf440804"
HEX = "text NOT NULL CHECK ({0} ~ '^[0-9a-f]{{64}}$')"
AMOUNT = "numeric(19,2) NOT NULL CHECK ({0} <> 0 AND {0} > -1e17 AND {0} < 1e17)"
EXPOSURE = "numeric(19,2) CHECK ({0} >= 0 AND {0} < 1e17)"
_KIND_NAMES = ("UNMATCHED_CREDIT", "POST_DISSOLUTION", "UNUSUAL_AMOUNT", "OFF_CYCLE")
_QUOTED = ", ".join(f"'{k}'" for k in _KIND_NAMES)
KINDS = f"({_QUOTED})"
SEVERITIES = "('HIGH', 'MEDIUM', 'LOW')"
STATUSES = "('REVIEW_REQUIRED', 'CONFIRMED_BY_HUMAN', 'DISMISSED_BY_HUMAN', 'SUPERSEDED')"
REVERSALS = "('AMBIGUOUS_CREDIT', 'CONTESTED', 'INCOMPLETE', 'MATCHED', 'NONE')"
# The status a decision code moves its case to; NULL: non-final, status unchanged.
_DECIDED = """CASE {d} WHEN 'RECOVERY_REQUESTED' THEN 'CONFIRMED_BY_HUMAN'
                  WHEN 'NO_ISSUE' THEN 'DISMISSED_BY_HUMAN'
                  WHEN 'CREDIT_CLEARED' THEN 'DISMISSED_BY_HUMAN' END"""
MEMBER_ONLY = (
    "CREATE POLICY case_member_only ON spa.{t} AS RESTRICTIVE FOR ALL TO PUBLIC "
    "USING (current_setting('app.auth_mode', true) IN ('member', 'service')) "
    "WITH CHECK (current_setting('app.auth_mode', true) IN ('member', 'service'))"
)
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

TABLES = [
    f"""CREATE TABLE spa.anomaly_run (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        manifest_id uuid NOT NULL,
        source text NOT NULL,
        period date NOT NULL CHECK (extract(day FROM period) = 1),
        rule_version text NOT NULL CHECK (rule_version = 'anom/1'),
        rule_fingerprint text NOT NULL CHECK (rule_fingerprint = '{FINGERPRINT}'),
        dup_run_id uuid NOT NULL,
        slots jsonb NOT NULL CHECK (jsonb_typeof(slots) = 'array'
            AND jsonb_array_length(slots) BETWEEN 1 AND 120),
        snapshot_digest {HEX.format("snapshot_digest")},
        company_digest {HEX.format("company_digest")},
        company_watermark timestamptz,
        -- Rows are stamped when inserted, not when committed; both tables are insert-only,
        -- so a late commit still moves the count.
        company_rows bigint NOT NULL CHECK (company_rows >= 0),
        counts jsonb NOT NULL CHECK (jsonb_typeof(counts) = 'object'),
        outcome text NOT NULL CHECK (outcome = 'EVALUATED'),
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        sealed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, manifest_id, rule_fingerprint, dup_run_id, snapshot_digest,
                company_digest),
        UNIQUE (tenant_id, id, source, period),
        FOREIGN KEY (tenant_id, manifest_id, source, period)
            REFERENCES spa.source_manifest (tenant_id, id, source, period),
        FOREIGN KEY (tenant_id, dup_run_id) REFERENCES spa.duplicate_run (tenant_id, id)
    )""",
    f"""CREATE TABLE spa.anomaly_flag (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        run_id uuid NOT NULL,
        payment_id uuid NOT NULL,
        kind text NOT NULL CHECK (kind IN {KINDS}),
        severity text NOT NULL CHECK (severity IN {SEVERITIES}),
        outcomes jsonb NOT NULL CHECK (jsonb_typeof(outcomes) = 'array'
            AND jsonb_array_length(outcomes) = 4),
        reversal text CHECK (reversal IN {REVERSALS}),
        credit_id uuid,
        amount {AMOUNT.format("amount")},
        digest {HEX.format("digest")},
        exposure {EXPOSURE.format("exposure")},
        credit_unresolved boolean NOT NULL,
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, run_id, payment_id, kind),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.anomaly_run (tenant_id, id),
        FOREIGN KEY (tenant_id, payment_id) REFERENCES spa.payment (tenant_id, id),
        FOREIGN KEY (tenant_id, credit_id) REFERENCES spa.payment (tenant_id, id),
        CHECK ((reversal IS NOT DISTINCT FROM 'MATCHED') = (credit_id IS NOT NULL)),
        CHECK ((kind = 'POST_DISSOLUTION') = (exposure IS NOT NULL)),
        CHECK (kind <> 'POST_DISSOLUTION' OR reversal IS NOT NULL),
        CHECK (exposure IS NULL OR exposure = CASE WHEN reversal = 'MATCHED' THEN 0
                                                   ELSE amount END),
        CHECK (NOT credit_unresolved OR reversal IN ('AMBIGUOUS_CREDIT', 'CONTESTED',
                                                    'INCOMPLETE'))
    )""",
    f"""CREATE TABLE spa.anomaly_case (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        case_key {HEX.format("case_key")},
        payment_id uuid NOT NULL,
        source text NOT NULL,
        period date NOT NULL,
        status text NOT NULL CHECK (status IN {STATUSES}),
        version integer NOT NULL CHECK (version >= 1),
        head_run_id uuid NOT NULL,
        digest {HEX.format("digest")},
        -- BETWEEN last: as the left side of an AND it restores as a different tree.
        kinds text[] NOT NULL CHECK (kinds <@ ARRAY[{_QUOTED}]::text[]
            AND cardinality(kinds) BETWEEN 1 AND 4),
        severity text NOT NULL CHECK (severity IN {SEVERITIES}),
        exposure {EXPOSURE.format("exposure")},
        credit_unresolved boolean NOT NULL,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, case_key),
        UNIQUE (tenant_id, payment_id),
        FOREIGN KEY (tenant_id, payment_id) REFERENCES spa.payment (tenant_id, id),
        FOREIGN KEY (tenant_id, head_run_id, source, period)
            REFERENCES spa.anomaly_run (tenant_id, id, source, period)
    )""",
    # Who decided what, on which evidence, and the label's provenance.
    f"""CREATE TABLE spa.anomaly_decision (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        case_id uuid NOT NULL,
        case_version integer NOT NULL CHECK (case_version >= 1),
        head_run_id uuid NOT NULL,
        digest {HEX.format("digest")},
        decision text NOT NULL CHECK (decision IN ('NO_ISSUE', 'CREDIT_CLEARED',
            'RECOVERY_REQUESTED', 'BUDGET_HOLDER_QUERY')),
        final boolean GENERATED ALWAYS AS (decision <> 'BUDGET_HOLDER_QUERY') STORED,
        actor_directory uuid NOT NULL,
        actor_oid uuid NOT NULL,
        actor_pseudonym text NOT NULL CHECK (actor_pseudonym ~ '^s1:[A-Za-z0-9_-]{{43}}$'),
        actor_role text NOT NULL CHECK (actor_role = 'assurance_analyst'),
        label_source text NOT NULL CHECK (label_source = 'HUMAN_REVIEW'),
        label_kind text NOT NULL CHECK (label_kind = 'WORKFLOW_DISPOSITION'),
        rule_fingerprint {HEX.format("rule_fingerprint")},
        idempotency_key uuid NOT NULL,
        request_digest {HEX.format("request_digest")},
        decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, case_id, case_version),
        UNIQUE (tenant_id, actor_directory, actor_oid, idempotency_key),
        FOREIGN KEY (tenant_id, case_id) REFERENCES spa.anomaly_case (tenant_id, id),
        FOREIGN KEY (tenant_id, head_run_id) REFERENCES spa.anomaly_run (tenant_id, id)
    )""",
]

# A recorded slot still matches the month as it stands: state, version and, when
# resolved, the supplier rule (as SPA-09 decides a slot changed).
_SLOTS_CURRENT = """NOT EXISTS (
            SELECT 1 FROM jsonb_to_recordset(r.slots)
                   AS d (period date, state text, manifest_id uuid, rule_fingerprint text)
              LEFT JOIN LATERAL (
                SELECT c.manifest_id,
                       CASE WHEN c.version_state = 'CURRENT' AND c.resolved
                            THEN 'CURRENT_RESOLVED' WHEN c.version_state = 'CURRENT'
                            THEN 'CURRENT_UNRESOLVED' ELSE c.version_state END AS state
                  FROM spa.month_supplier_coverage c
                 WHERE c.tenant_id = r.tenant_id AND c.source = r.source
                   AND c.period = d.period LIMIT 1) cur ON true
              LEFT JOIN LATERAL (
                SELECT x.rule_fingerprint FROM spa.supplier_resolution x
                 WHERE x.tenant_id = r.tenant_id AND x.manifest_id = cur.manifest_id
                   AND x.rule_version = 'name-norm/1' LIMIT 1) curx ON true
             WHERE coalesce(cur.state, 'ABSENT') IS DISTINCT FROM d.state
                OR cur.manifest_id IS DISTINCT FROM d.manifest_id
                OR (CASE WHEN cur.state = 'CURRENT_RESOLVED' THEN curx.rule_fingerprint END)
                   IS DISTINCT FROM d.rule_fingerprint)
        AND EXISTS (
            SELECT 1 FROM jsonb_to_recordset(r.slots) AS d (period date, manifest_id uuid)
             WHERE d.period = r.period AND d.manifest_id = r.manifest_id)"""
# The pinned duplicate run is the latest sealed one and its own snapshot still holds,
# including months past the anomaly scope (a later credit can reverse a payment).
_DUP_CURRENT = """r.dup_run_id = (
            SELECT d.id FROM spa.duplicate_run d
              JOIN spa.duplicate_run_seal s ON s.tenant_id = d.tenant_id AND s.run_id = d.id
             WHERE d.tenant_id = r.tenant_id AND d.source = r.source AND d.period = r.period
             ORDER BY s.sealed_at DESC, d.id DESC LIMIT 1)
        AND NOT EXISTS (
            SELECT 1 FROM spa.duplicate_run_slot ds
              LEFT JOIN LATERAL (
                SELECT c.manifest_id,
                       CASE WHEN c.version_state = 'CURRENT' AND c.resolved
                            THEN 'CURRENT_RESOLVED' WHEN c.version_state = 'CURRENT'
                            THEN 'CURRENT_UNRESOLVED' ELSE c.version_state END AS state
                  FROM spa.month_supplier_coverage c
                 WHERE c.tenant_id = ds.tenant_id AND c.source = ds.source
                   AND c.period = ds.period LIMIT 1) cur ON true
              LEFT JOIN LATERAL (
                SELECT x.rule_fingerprint FROM spa.supplier_resolution x
                 WHERE x.tenant_id = ds.tenant_id AND x.manifest_id = cur.manifest_id
                   AND x.rule_version = 'name-norm/1' LIMIT 1) curx ON true
             WHERE ds.tenant_id = r.tenant_id AND ds.run_id = r.dup_run_id
               AND (coalesce(cur.state, 'ABSENT') IS DISTINCT FROM ds.state
                    OR cur.manifest_id IS DISTINCT FROM ds.manifest_id
                    OR (CASE WHEN cur.state = 'CURRENT_RESOLVED' THEN curx.rule_fingerprint END)
                       IS DISTINCT FROM ds.rule_fingerprint))"""
_COMPANY_CURRENT = "(w.n = r.company_rows AND (w.at IS NULL OR w.at <= r.company_watermark))"

FUNCTION = f"""CREATE FUNCTION spa.anomaly_evidence_state()
        RETURNS TABLE (source text, period date, run_id uuid, state text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
        WITH t AS (
            SELECT {CURRENT_TENANT} AS id
             WHERE current_setting('app.auth_mode', true) IN ('member', 'service')
               AND {CURRENT_TENANT} IS NOT NULL),
        w AS (
            SELECT greatest(
                (SELECT max(sc.created_at) FROM spa.supplier_company sc, t
                  WHERE sc.tenant_id = t.id),
                (SELECT max(cc.checked_at) FROM spa.company_check cc, t
                  WHERE cc.tenant_id = t.id)) AS at,
                (SELECT count(*) FROM spa.supplier_company sc, t WHERE sc.tenant_id = t.id)
              + (SELECT count(*) FROM spa.company_check cc, t WHERE cc.tenant_id = t.id) AS n),
        r AS (
            SELECT DISTINCT ON (ar.source, ar.period) ar.tenant_id, ar.id, ar.manifest_id,
                   ar.source, ar.period, ar.dup_run_id, ar.slots, ar.company_watermark,
                   ar.company_rows
              FROM spa.anomaly_run ar, t
             WHERE ar.tenant_id = t.id
             ORDER BY ar.source, ar.period, ar.sealed_at DESC, ar.id DESC)
        SELECT r.source, r.period, r.id,
               CASE WHEN {_SLOTS_CURRENT}
                     AND {_DUP_CURRENT}
                     AND {_COMPANY_CURRENT} THEN 'CURRENT' ELSE 'STALE' END
          FROM r, w
        UNION ALL
        -- A month with a current version and no run yet: its figure isn't current.
        SELECT DISTINCT c.source, c.period, NULL::uuid, 'MISSING'
          FROM spa.month_supplier_coverage c, t
         WHERE c.tenant_id = t.id AND c.version_state = 'CURRENT'
           AND NOT EXISTS (SELECT 1 FROM r WHERE r.source = c.source AND r.period = c.period)
    $$"""

# The currency role's extra reads, only through the function. duplicate_run_seal already
# carries the role's policy (0008); it gains one column.
CURRENCY_READS = {
    "anomaly_run": "tenant_id, id, manifest_id, source, period, dup_run_id, slots, "
    "company_watermark, company_rows, sealed_at",
    "supplier_company": "tenant_id, created_at",
    "company_check": "tenant_id, checked_at",
}
_NEW_POLICIES = tuple(CURRENCY_READS)

CURRENCY = [
    *(
        f"GRANT SELECT ({cols}) ON spa.{t} TO spa_case_currency"
        for t, cols in CURRENCY_READS.items()
    ),
    "GRANT SELECT (sealed_at) ON spa.duplicate_run_seal TO spa_case_currency",
    *(
        f"CREATE POLICY case_currency_read ON spa.{t} AS PERMISSIVE FOR SELECT "
        f"TO spa_case_currency USING (tenant_id = {CURRENT_TENANT})"
        for t in _NEW_POLICIES
    ),
    FUNCTION,
    "REVOKE ALL ON FUNCTION spa.anomaly_evidence_state() FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION spa.anomaly_evidence_state() TO spa_app, spa_worker",
    # Hand the function to its NOLOGIN owner (the 0001 pattern).
    "GRANT CREATE ON SCHEMA spa TO spa_case_currency",
    "ALTER FUNCTION spa.anomaly_evidence_state() OWNER TO spa_case_currency",
    "REVOKE CREATE ON SCHEMA spa FROM spa_case_currency",
]


def _plpgsql(name: str, body: str, declare: str = "") -> list[str]:
    return [
        f"""CREATE FUNCTION spa.{name}() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        {declare}
        BEGIN
{body}
        END
    $$""",
        f"REVOKE ALL ON FUNCTION spa.{name}() FROM PUBLIC",
    ]


GUARDS = [
    # The worker opens a case at version 1 and then moves its head (same evidence), gives
    # it a new version, reopens or supersedes it; a person moves it only by a decision
    # recorded for its current version.
    *_plpgsql(
        "guard_anomaly_case",
        f"""            IF TG_OP = 'INSERT' THEN
                IF NEW.status = 'REVIEW_REQUIRED' AND NEW.version = 1 THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'anomaly_case: a new case starts for review at version 1';
            END IF;
            IF current_user = 'spa_app' THEN
                IF NEW.version = OLD.version + 1 AND OLD.status = 'REVIEW_REQUIRED'
                   AND EXISTS (SELECT 1 FROM spa.anomaly_decision d
                                WHERE d.tenant_id = NEW.tenant_id AND d.case_id = NEW.id
                                  AND d.case_version = OLD.version
                                  AND NEW.status = coalesce({_DECIDED.format(d="d.decision")},
                                                            'REVIEW_REQUIRED')) THEN
                    RETURN NEW;
                END IF;
                RAISE EXCEPTION 'anomaly_case: a recorded decision only';
            END IF;
            IF NEW.version = OLD.version AND NEW.status = OLD.status
               AND NEW.digest = OLD.digest THEN
                RETURN NEW;  -- the head run moves on unchanged evidence
            END IF;
            IF NEW.version = OLD.version + 1
               AND (NEW.status = 'REVIEW_REQUIRED'
                    OR (NEW.status = 'SUPERSEDED' AND OLD.status = 'REVIEW_REQUIRED')) THEN
                RETURN NEW;  -- a new version, a reopening or a supersession
            END IF;
            RAISE EXCEPTION 'anomaly_case: a moved head, a new version or a supersession only';""",
    ),
    # A decision binds to the locked, decidable case and its head run on current evidence.
    *_plpgsql(
        "guard_anomaly_decision",
        """            IF current_user <> 'spa_app'
               OR current_setting('app.auth_mode', true) IS DISTINCT FROM 'member'
               OR NEW.actor_oid IS DISTINCT FROM
                  NULLIF(current_setting('app.auth_oid', true), '')::uuid
               OR NEW.actor_directory IS DISTINCT FROM
                  NULLIF(current_setting('app.auth_tid', true), '')::uuid THEN
                RAISE EXCEPTION 'only the signed-in person decides';
            END IF;
            SELECT * INTO cas FROM spa.anomaly_case
             WHERE tenant_id = NEW.tenant_id AND id = NEW.case_id FOR UPDATE;
            IF NOT FOUND OR cas.status <> 'REVIEW_REQUIRED' OR cas.version <> NEW.case_version
               OR cas.head_run_id <> NEW.head_run_id OR cas.digest <> NEW.digest
               OR NOT EXISTS (SELECT 1 FROM spa.anomaly_evidence_state() e
                               WHERE e.run_id = NEW.head_run_id AND e.state = 'CURRENT') THEN
                RAISE EXCEPTION 'decision must cite the case as it stands on current evidence';
            END IF;
            RETURN NEW;""",
        declare="DECLARE cas spa.anomaly_case;",
    ),
    # At commit: the case moved by one version to the status the decision names.
    *_plpgsql(
        "require_anomaly_transition",
        f"""            IF NOT EXISTS (SELECT 1 FROM spa.anomaly_case c
                            WHERE c.tenant_id = NEW.tenant_id AND c.id = NEW.case_id
                              AND c.version = NEW.case_version + 1
                              AND c.status = coalesce({_DECIDED.format(d="NEW.decision")},
                                                      'REVIEW_REQUIRED')) THEN
                RAISE EXCEPTION 'a decision commits only with its case transition';
            END IF;
            RETURN NULL;""",
    ),
]
_FUNCTIONS = ("guard_anomaly_case", "guard_anomaly_decision", "require_anomaly_transition")

TRIGGERS = [
    "CREATE TRIGGER anomaly_case_lifecycle BEFORE INSERT OR UPDATE ON spa.anomaly_case "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_anomaly_case()",
    "CREATE TRIGGER anomaly_decision_binds BEFORE INSERT ON spa.anomaly_decision "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_anomaly_decision()",
    "CREATE CONSTRAINT TRIGGER anomaly_decision_transition AFTER INSERT ON "
    "spa.anomaly_decision DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION spa.require_anomaly_transition()",
]

INSERT_ONLY = ("anomaly_run", "anomaly_flag", "anomaly_decision")
TABLE_NAMES = ("anomaly_decision", "anomaly_case", "anomaly_flag", "anomaly_run")

WORKER_INSERTS = {
    "anomaly_run": (
        "tenant_id, id, manifest_id, source, period, rule_version, rule_fingerprint, "
        "dup_run_id, slots, snapshot_digest, company_digest, company_watermark, company_rows, "
        "counts, outcome"
    ),
    "anomaly_flag": (
        "tenant_id, id, run_id, payment_id, kind, severity, outcomes, reversal, credit_id, "
        "amount, digest, exposure, credit_unresolved"
    ),
    "anomaly_case": (
        "tenant_id, id, case_key, payment_id, source, period, status, version, head_run_id, "
        "digest, kinds, severity, exposure, credit_unresolved"
    ),
}
WORKER_CASE_UPDATE = (
    "status, version, head_run_id, digest, kinds, severity, exposure, credit_unresolved, updated_at"
)
APP_DECISION_INSERT = (
    "tenant_id, id, case_id, case_version, head_run_id, digest, decision, actor_directory, "
    "actor_oid, actor_pseudonym, actor_role, label_source, label_kind, rule_fingerprint, "
    "idempotency_key, request_digest"
)
APP_CASE_UPDATE = "status, version, updated_at"

GRANTS = [
    *(f"GRANT SELECT, INSERT ({c}) ON spa.{t} TO spa_worker" for t, c in WORKER_INSERTS.items()),
    "GRANT SELECT ON spa.anomaly_decision TO spa_worker",
    f"GRANT UPDATE ({WORKER_CASE_UPDATE}) ON spa.anomaly_case TO spa_worker",
    *(f"GRANT SELECT ON spa.{t} TO spa_app" for t in TABLE_NAMES),
    f"GRANT INSERT ({APP_DECISION_INSERT}) ON spa.anomaly_decision TO spa_app",
    f"GRANT UPDATE ({APP_CASE_UPDATE}) ON spa.anomaly_case TO spa_app",
]


def _immutable(name: str) -> list[str]:
    return [
        f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON spa.{name} "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        f"CREATE TRIGGER {name}_no_truncate BEFORE TRUNCATE ON spa.{name} "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the anomaly tables, their guards, the currency function and the grants."""
    security: list[str] = []
    for name in TABLE_NAMES:
        security += [
            *forced_rls(f"spa.{name}"),
            tenant_policy(f"spa.{name}"),
            MEMBER_ONLY.format(t=name),
        ]
    immutable = [s for name in INSERT_ONLY for s in _immutable(name)]
    immutable += [
        "CREATE TRIGGER anomaly_case_no_delete BEFORE DELETE ON spa.anomaly_case "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        "CREATE TRIGGER anomaly_case_no_truncate BEFORE TRUNCATE ON spa.anomaly_case "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]
    _execute([*TABLES, *security, *CURRENCY, *GUARDS, *TRIGGERS, *immutable, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse while any anomaly row exists."""
    _execute(
        [
            *(
                f"ALTER TABLE spa.{t} ADD CONSTRAINT {t}_downgrade_refused CHECK (false)"
                for t in TABLE_NAMES
            ),
            "DROP TABLE " + ", ".join(f"spa.{t}" for t in TABLE_NAMES),
            *(f"DROP FUNCTION spa.{f}()" for f in _FUNCTIONS),
            # Only the owner can drop the function; the migrator enters it briefly.
            "SET ROLE spa_case_currency",
            "DROP FUNCTION spa.anomaly_evidence_state()",
            "RESET ROLE",
            "DROP POLICY case_currency_read ON spa.company_check",
            "DROP POLICY case_currency_read ON spa.supplier_company",
            "REVOKE ALL ON spa.company_check FROM spa_case_currency",
            "REVOKE ALL ON spa.supplier_company FROM spa_case_currency",
            "REVOKE SELECT (sealed_at) ON spa.duplicate_run_seal FROM spa_case_currency",
        ]
    )
