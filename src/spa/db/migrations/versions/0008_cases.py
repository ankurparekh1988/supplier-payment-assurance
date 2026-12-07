"""Duplicate review cases: builds, revisions, lineage and human decisions (FR-6, FR-12).

Revision ID: 0008
Revises: 0007

A **build** is one generation of the tenant's case state, published from one immutable
plan in fenced batches and a seal. Each case **revision** is sealed in the transaction
that writes it, exactly as SPA-09 seals a run: a deferred check refuses a revision that
would commit without its seal, no child row is accepted once it exists, and the seal
recounts the arithmetic, flags and lines from the stored rows. Credits and flags are
cited by key, so a forged or non-``MATCHED`` credit can't be stored.

A **decision** cites the current build's projection row of the case's head revision and
the case's locked version; the case must move by exactly one version to the status the
decision code names, in the same transaction, or nothing commits. Only a person (the API
role, member mode) can insert a decision.

``spa.case_evidence_state()`` is the API's one read of evidence currency: a fixed-body
function owned by a NOLOGIN role with read-only grants and tenant policies (owner
approval 2026-12-06), returning nothing for any mode but member or service.

The SPA-09 change is additive: one unique key on ``duplicate_flag`` that carries the
class, plus the currency role's read grants and policies.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

from alembic import op

from spa.db.rls import classification_column, classification_policy, forced_rls, tenant_policy

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None

HEX = "text NOT NULL CHECK ({0} ~ '^[0-9a-f]{{64}}$')"
COUNT = "integer NOT NULL CHECK ({0} >= 0)"
# Exact, finite, |x| < 10**17 (Exposure); the range check also refuses NaN and infinity.
EXPOSURE = "numeric(20,2) NOT NULL CHECK ({0} > -1e17 AND {0} < 1e17)"
MONEY = "numeric(14,2) NOT NULL CHECK ({0} > 0 AND {0} < 1e12)"
FAMILIES = "('SAME_SUPPLIER', 'NEAR_ALIAS')"
OPEN = "('REVIEW_REQUIRED', 'INCOMPLETE', 'SUPERSEDED')"
TERMINAL = "('CONFIRMED_BY_HUMAN', 'DISMISSED_BY_HUMAN')"
REASONS = "'{GAP_TARGET,CREDIT_UNRESOLVED,MEMBER_UNTARGETED,SCOPE_EDGE}'::text[]"
_RULE_FAMILY = """CASE WHEN {r} = 'NEAR_ALIAS_WINDOW' THEN 'NEAR_ALIAS'
                       ELSE 'SAME_SUPPLIER' END"""
# The status a decision code moves its case to; NULL: non-final.
_DECIDED = """CASE {d} WHEN 'DUPLICATE_RECOVERY_REQUESTED' THEN 'CONFIRMED_BY_HUMAN'
                  WHEN 'NOT_DUPLICATE' THEN 'DISMISSED_BY_HUMAN'
                  WHEN 'CREDIT_CLEARED' THEN 'DISMISSED_BY_HUMAN' END"""
MEMBER_ONLY = (
    "CREATE POLICY case_member_only ON spa.{t} AS RESTRICTIVE FOR ALL TO PUBLIC "
    "USING (current_setting('app.auth_mode', true) IN ('member', 'service')) "
    "WITH CHECK (current_setting('app.auth_mode', true) IN ('member', 'service'))"
)
CURRENT_TENANT = "NULLIF(current_setting('app.tenant_id', true), '')::uuid"

TABLES = [
    # The Q9 key: case_flag cites a flag together with its class.
    "ALTER TABLE spa.duplicate_flag ADD CONSTRAINT duplicate_flag_class_key "
    "UNIQUE (tenant_id, run_id, pair_key, restricted_class)",
    f"""CREATE TABLE spa.case_build (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        generation bigint NOT NULL CHECK (generation > 0),
        started_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        publish_seconds integer NOT NULL CHECK (publish_seconds BETWEEN 1 AND 3600),
        target_digest {HEX.format("target_digest")},
        case_state_digest {HEX.format("case_state_digest")},
        plan_digest {HEX.format("plan_digest")},
        targets {COUNT.format("targets")},
        batches {COUNT.format("batches")},
        projections {COUNT.format("projections")},
        new_cases {COUNT.format("new_cases")},
        revisions {COUNT.format("revisions")},
        links {COUNT.format("links")},
        supersessions {COUNT.format("supersessions")},
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, generation)
    )""",
    """CREATE TABLE spa.case_build_target (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        build_id uuid NOT NULL,
        source text NOT NULL,
        period date NOT NULL CHECK (period = date_trunc('month', period)::date),
        version_state text NOT NULL CHECK (version_state IN ('CURRENT_RESOLVED',
            'CURRENT_UNRESOLVED', 'PENDING', 'UNAVAILABLE')),
        manifest_id uuid,
        resolution_fingerprint text,
        run_id uuid,
        PRIMARY KEY (tenant_id, build_id, source, period),
        FOREIGN KEY (tenant_id, build_id) REFERENCES spa.case_build (tenant_id, id),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.duplicate_run (tenant_id, id),
        CHECK (run_id IS NULL OR version_state = 'CURRENT_RESOLVED')
    )""",
    f"""CREATE TABLE spa.case_build_batch_plan (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        build_id uuid NOT NULL,
        batch_no integer NOT NULL CHECK (batch_no > 0),
        kind text NOT NULL CHECK (kind IN ('COMPONENT', 'SUPERSEDE')),
        items integer NOT NULL CHECK (items > 0),
        rows integer NOT NULL CHECK (rows > 0),
        items_digest {HEX.format("items_digest")},
        PRIMARY KEY (tenant_id, build_id, batch_no),
        FOREIGN KEY (tenant_id, build_id) REFERENCES spa.case_build (tenant_id, id)
    )""",
    f"""CREATE TABLE spa.review_case (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        case_key {HEX.format("case_key")},
        case_type text NOT NULL CHECK (case_type = 'DUPLICATE'),
        family text NOT NULL CHECK (family IN {FAMILIES}),
        status text NOT NULL CHECK (status IN {OPEN} OR status IN {TERMINAL}),
        version integer NOT NULL CHECK (version >= 1),
        revision_no integer NOT NULL CHECK (revision_no >= 1),
        superseded_by uuid,
        origin_case_id uuid,
        created_build_id uuid NOT NULL,
        last_decision_id uuid,
        created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, case_key),
        UNIQUE (tenant_id, id, family, restricted_class),
        FOREIGN KEY (tenant_id, created_build_id) REFERENCES spa.case_build (tenant_id, id),
        FOREIGN KEY (tenant_id, superseded_by, family, restricted_class)
            REFERENCES spa.review_case (tenant_id, id, family, restricted_class),
        FOREIGN KEY (tenant_id, origin_case_id, family, restricted_class)
            REFERENCES spa.review_case (tenant_id, id, family, restricted_class),
        CHECK (superseded_by IS NULL OR status = 'SUPERSEDED'),
        CHECK (superseded_by IS DISTINCT FROM id AND origin_case_id IS DISTINCT FROM id)
    )""",
    f"""CREATE TABLE spa.case_revision (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        case_id uuid NOT NULL,
        revision_no integer NOT NULL CHECK (revision_no >= 1),
        family text NOT NULL,
        build_id uuid NOT NULL,
        anchor_payment_id uuid NOT NULL,
        grouping_key {HEX.format("grouping_key")},
        amount {MONEY.format("amount")},
        n integer NOT NULL CHECK (n >= 2),
        m integer NOT NULL CHECK (m >= 0),
        candidate_flags integer NOT NULL CHECK (candidate_flags >= 1),
        suppressed_flags {COUNT.format("suppressed_flags")},
        severity text NOT NULL CHECK (severity IN ('HIGH', 'MEDIUM', 'LOW')),
        reasons text[] NOT NULL CHECK (reasons <@ {REASONS}),
        exposure {EXPOSURE.format("exposure")},
        digest {HEX.format("digest")},
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        CHECK (m <= n - 1 AND exposure >= 0 AND exposure = (n - 1 - m) * amount),
        PRIMARY KEY (tenant_id, case_id, revision_no),
        UNIQUE (tenant_id, case_id, revision_no, family, restricted_class),
        FOREIGN KEY (tenant_id, case_id, family, restricted_class)
            REFERENCES spa.review_case (tenant_id, id, family, restricted_class),
        FOREIGN KEY (tenant_id, build_id) REFERENCES spa.case_build (tenant_id, id),
        FOREIGN KEY (tenant_id, anchor_payment_id) REFERENCES spa.payment (tenant_id, id)
    )""",
    f"""CREATE TABLE spa.case_revision_seal (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        case_id uuid NOT NULL,
        revision_no integer NOT NULL,
        flags {COUNT.format("flags")},
        lines {COUNT.format("lines")},
        PRIMARY KEY (tenant_id, case_id, revision_no),
        FOREIGN KEY (tenant_id, case_id, revision_no)
            REFERENCES spa.case_revision (tenant_id, case_id, revision_no)
    )""",
    f"""CREATE TABLE spa.case_flag (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        case_id uuid NOT NULL,
        revision_no integer NOT NULL,
        family text NOT NULL,
        run_id uuid NOT NULL,
        pair_key {HEX.format("pair_key")},
        rule text NOT NULL,
        earlier_payment_id uuid NOT NULL,
        later_payment_id uuid NOT NULL,
        disposition text NOT NULL,
        reversal_status text NOT NULL,
        credit_payment_id uuid,
        severity text NOT NULL,
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        CHECK (family = {_RULE_FAMILY.format(r="rule")}),
        PRIMARY KEY (tenant_id, case_id, revision_no, pair_key),
        FOREIGN KEY (tenant_id, case_id, revision_no, family, restricted_class)
            REFERENCES spa.case_revision (tenant_id, case_id, revision_no, family,
                                          restricted_class),
        FOREIGN KEY (tenant_id, run_id, pair_key, restricted_class)
            REFERENCES spa.duplicate_flag (tenant_id, run_id, pair_key, restricted_class)
    )""",
    # Provenance: a ROW status cites the stored reversal row (and, for MATCHED, its credit
    # by key); the paired checks keep every key column non-null whenever it must apply.
    f"""CREATE TABLE spa.case_payment (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        case_id uuid NOT NULL,
        revision_no integer NOT NULL,
        family text NOT NULL,
        payment_id uuid NOT NULL,
        role text NOT NULL CHECK (role IN ('ORIGINAL', 'COPY')),
        gross {MONEY.format("gross")},
        target_run_id uuid,
        reversal_source text NOT NULL CHECK (reversal_source IN ('ROW', 'DERIVED', 'NO_RUN')),
        reversal_row_run_id uuid,
        reversal_status text NOT NULL CHECK (reversal_status IN ('MATCHED', 'CONTESTED',
            'AMBIGUOUS_CREDIT', 'INCOMPLETE', 'NONE', 'UNKNOWN')),
        credit_payment_id uuid,
        contribution {EXPOSURE.format("contribution")},
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        CHECK ((reversal_source = 'ROW') = (reversal_row_run_id IS NOT NULL)),
        CHECK (reversal_row_run_id IS NULL OR reversal_row_run_id = target_run_id),
        CHECK ((credit_payment_id IS NOT NULL) = (reversal_status = 'MATCHED')),
        CHECK (reversal_status <> 'MATCHED' OR reversal_source = 'ROW'),
        CHECK ((reversal_source = 'NO_RUN') = (target_run_id IS NULL)),
        CHECK ((reversal_source = 'NO_RUN') = (reversal_status = 'UNKNOWN')),
        CHECK (reversal_source <> 'DERIVED' OR reversal_status IN ('NONE', 'INCOMPLETE')),
        PRIMARY KEY (tenant_id, case_id, revision_no, payment_id),
        FOREIGN KEY (tenant_id, case_id, revision_no, family, restricted_class)
            REFERENCES spa.case_revision (tenant_id, case_id, revision_no, family,
                                          restricted_class),
        FOREIGN KEY (tenant_id, payment_id) REFERENCES spa.payment (tenant_id, id),
        FOREIGN KEY (tenant_id, target_run_id) REFERENCES spa.duplicate_run (tenant_id, id),
        FOREIGN KEY (tenant_id, reversal_row_run_id, payment_id)
            REFERENCES spa.duplicate_reversal (tenant_id, run_id, payment_id),
        FOREIGN KEY (tenant_id, reversal_row_run_id, payment_id, reversal_status,
                     credit_payment_id)
            REFERENCES spa.duplicate_reversal
                (tenant_id, run_id, payment_id, status, credit_payment_id)
    )""",
    "CREATE INDEX case_payment_by_payment ON spa.case_payment (tenant_id, payment_id)",
    f"""CREATE TABLE spa.case_build_case (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        build_id uuid NOT NULL,
        batch_no integer NOT NULL CHECK (batch_no > 0),
        case_id uuid NOT NULL,
        revision_no integer NOT NULL,
        family text NOT NULL,
        digest {HEX.format("digest")},
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        PRIMARY KEY (tenant_id, build_id, case_id),
        UNIQUE (tenant_id, build_id, case_id, revision_no, restricted_class),
        FOREIGN KEY (tenant_id, build_id) REFERENCES spa.case_build (tenant_id, id),
        FOREIGN KEY (tenant_id, case_id, revision_no, family, restricted_class)
            REFERENCES spa.case_revision (tenant_id, case_id, revision_no, family,
                                          restricted_class)
    )""",
    f"""CREATE TABLE spa.case_link (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        case_id uuid NOT NULL,
        related_case_id uuid NOT NULL,
        family text NOT NULL,
        build_id uuid NOT NULL,
        batch_no integer NOT NULL CHECK (batch_no > 0),
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        CHECK (case_id <> related_case_id),
        PRIMARY KEY (tenant_id, case_id, related_case_id),
        FOREIGN KEY (tenant_id, case_id, family, restricted_class)
            REFERENCES spa.review_case (tenant_id, id, family, restricted_class),
        FOREIGN KEY (tenant_id, related_case_id, family, restricted_class)
            REFERENCES spa.review_case (tenant_id, id, family, restricted_class),
        FOREIGN KEY (tenant_id, build_id) REFERENCES spa.case_build (tenant_id, id)
    )""",
    """CREATE TABLE spa.case_build_supersede (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        build_id uuid NOT NULL,
        batch_no integer NOT NULL CHECK (batch_no > 0),
        case_id uuid NOT NULL,
        superseded_by uuid,
        PRIMARY KEY (tenant_id, build_id, case_id),
        FOREIGN KEY (tenant_id, build_id) REFERENCES spa.case_build (tenant_id, id),
        FOREIGN KEY (tenant_id, case_id) REFERENCES spa.review_case (tenant_id, id),
        FOREIGN KEY (tenant_id, superseded_by) REFERENCES spa.review_case (tenant_id, id)
    )""",
    f"""CREATE TABLE spa.case_build_batch (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        build_id uuid NOT NULL,
        batch_no integer NOT NULL,
        items_digest {HEX.format("items_digest")},
        PRIMARY KEY (tenant_id, build_id, batch_no),
        FOREIGN KEY (tenant_id, build_id, batch_no)
            REFERENCES spa.case_build_batch_plan (tenant_id, build_id, batch_no)
    )""",
    f"""CREATE TABLE spa.case_build_seal (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        build_id uuid NOT NULL,
        aggregate {EXPOSURE.format("aggregate")} CHECK (aggregate >= 0),
        components {COUNT.format("components")},
        incomplete_components {COUNT.format("incomplete_components")},
        gap_targets {COUNT.format("gap_targets")},
        sealed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, build_id),
        FOREIGN KEY (tenant_id, build_id) REFERENCES spa.case_build (tenant_id, id)
    )""",
    # FR-12 and FR-15: who decided what, on which evidence, and the label's provenance.
    f"""CREATE TABLE spa.review_decision (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        case_id uuid NOT NULL,
        case_version integer NOT NULL CHECK (case_version >= 1),
        revision_no integer NOT NULL,
        build_id uuid NOT NULL,
        decision text NOT NULL CHECK (decision IN ('NOT_DUPLICATE', 'CREDIT_CLEARED',
            'DUPLICATE_RECOVERY_REQUESTED', 'BUDGET_HOLDER_QUERY')),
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
        {classification_column()},
        CHECK (restricted_class = 'STANDARD'),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, case_id, case_version),
        UNIQUE (tenant_id, actor_directory, actor_oid, idempotency_key),
        FOREIGN KEY (tenant_id, build_id, case_id, revision_no, restricted_class)
            REFERENCES spa.case_build_case (tenant_id, build_id, case_id, revision_no,
                                            restricted_class)
    )""",
    "CREATE UNIQUE INDEX review_decision_one_final ON spa.review_decision (tenant_id, case_id) "
    "WHERE final",
    # Cycles, closed once every table exists. The head pointer and the decision pointer
    # are checked at commit, after the rows they name are written.
    "ALTER TABLE spa.review_case ADD CONSTRAINT review_case_head FOREIGN KEY "
    "(tenant_id, id, revision_no) REFERENCES spa.case_revision (tenant_id, case_id, "
    "revision_no) DEFERRABLE INITIALLY DEFERRED",
    "ALTER TABLE spa.review_case ADD CONSTRAINT review_case_last_decision FOREIGN KEY "
    "(tenant_id, last_decision_id) REFERENCES spa.review_decision (tenant_id, id) "
    "DEFERRABLE INITIALLY DEFERRED",
]

# The current target set, exactly as SPA-09 decides a run is current (0007's _current
# and _STALE_SLOT, copied verbatim: migrations are frozen). {t}: the tenant expression.
_CURRENT_TARGETS = """SELECT c.source, c.period,
               CASE WHEN c.version_state = 'CURRENT' AND c.resolved THEN 'CURRENT_RESOLVED'
                    WHEN c.version_state = 'CURRENT' THEN 'CURRENT_UNRESOLVED'
                    ELSE c.version_state END AS version_state,
               c.manifest_id,
               CASE WHEN c.version_state = 'CURRENT' AND c.resolved
                    THEN x.rule_fingerprint END AS resolution_fingerprint,
               (SELECT r.id FROM spa.duplicate_run r
                  JOIN spa.duplicate_run_seal s ON s.tenant_id = r.tenant_id AND s.run_id = r.id
                 WHERE r.tenant_id = c.tenant_id AND r.source = c.source
                   AND r.period = c.period AND r.manifest_id = c.manifest_id
                   AND c.version_state = 'CURRENT' AND c.resolved
                   AND NOT EXISTS (
                        SELECT 1 FROM spa.duplicate_run_slot d
                          LEFT JOIN LATERAL (
                            SELECT c2.manifest_id,
                                   CASE WHEN c2.version_state = 'CURRENT' AND c2.resolved
                                        THEN 'CURRENT_RESOLVED' WHEN c2.version_state = 'CURRENT'
                                        THEN 'CURRENT_UNRESOLVED' ELSE c2.version_state END
                                   AS state
                              FROM spa.month_supplier_coverage c2
                             WHERE c2.tenant_id = d.tenant_id AND c2.source = d.source
                               AND c2.period = d.period LIMIT 1) cur ON true
                          LEFT JOIN LATERAL (
                            SELECT x2.rule_fingerprint FROM spa.supplier_resolution x2
                             WHERE x2.tenant_id = d.tenant_id AND x2.manifest_id = cur.manifest_id
                               AND x2.rule_version = 'name-norm/1' LIMIT 1) curx ON true
                         WHERE d.tenant_id = r.tenant_id AND d.run_id = r.id
                           AND (coalesce(cur.state, 'ABSENT') IS DISTINCT FROM d.state
                                OR cur.manifest_id IS DISTINCT FROM d.manifest_id
                                OR (CASE WHEN cur.state = 'CURRENT_RESOLVED'
                                         THEN curx.rule_fingerprint END)
                                   IS DISTINCT FROM d.rule_fingerprint))
                 LIMIT 1) AS run_id
          FROM spa.month_supplier_coverage c
          LEFT JOIN LATERAL (
            SELECT x.rule_fingerprint FROM spa.supplier_resolution x
             WHERE x.tenant_id = c.tenant_id AND x.manifest_id = c.manifest_id
               AND x.rule_version = 'name-norm/1' LIMIT 1) x ON true
         WHERE c.tenant_id = {t}"""

# True when the build's stored target set equals the current one exactly (new and
# removed months included). {t}: tenant, {b}: build id.
_TARGETS_CURRENT = f"""NOT EXISTS (
            SELECT 1 FROM ({_CURRENT_TARGETS}) cur
              FULL JOIN (SELECT * FROM spa.case_build_target
                          WHERE tenant_id = {{t}} AND build_id = {{b}}) bt
                ON bt.source = cur.source AND bt.period = cur.period
             WHERE cur.source IS NULL OR bt.source IS NULL
                OR (cur.version_state, cur.manifest_id, cur.resolution_fingerprint, cur.run_id)
                   IS DISTINCT FROM
                   (bt.version_state, bt.manifest_id, bt.resolution_fingerprint, bt.run_id))"""

# A build may still write: the tenant's newest generation, unsealed, within its deadline.
_BUILD_OPEN = """EXISTS (
            SELECT 1 FROM spa.case_build ob
             WHERE ob.tenant_id = {t} AND ob.id = {b}
               AND ob.generation = (SELECT max(x.generation) FROM spa.case_build x
                                    WHERE x.tenant_id = {t})
               AND clock_timestamp() < ob.started_at + make_interval(secs => ob.publish_seconds)
               AND NOT EXISTS (SELECT 1 FROM spa.case_build_seal s
                                WHERE s.tenant_id = {t} AND s.build_id = {b}))"""


# The tenant's case lock key: SHA-256 over length-prefixed "spa.cases" and the tenant id,
# first 8 bytes as a signed bigint (the same as spa.db.cases.case_lock_key).
_CASE_LOCK_KEY = """('x' || substr(encode(sha256(int4send(9) || convert_to('spa.cases', 'UTF8')
            || int4send(octet_length(convert_to(({t})::text, 'UTF8')))
            || convert_to(({t})::text, 'UTF8')), 'hex'), 1, 16))::bit(64)::bigint"""
_NEWEST = """(SELECT nb.id FROM spa.case_build nb WHERE nb.tenant_id = NEW.tenant_id
                ORDER BY nb.generation DESC LIMIT 1)"""


def _f(expr: str) -> str:
    return f"spa.dup_field(({expr})::text)"


_LINKS = """(SELECT string_agg(l.related_case_id::text, ',' ORDER BY l.related_case_id::text
                                      COLLATE "C")
               FROM spa.case_link l
              WHERE l.tenant_id = p.tenant_id AND l.build_id = p.build_id
                AND l.case_id = p.case_id AND l.batch_no = p.batch_no)"""
_COMPONENT_DIGEST = f"""encode(sha256(spa.dup_field('COMPONENT') || coalesce((
            SELECT string_agg({_f("p.case_id")} || {_f("p.revision_no")} || {_f("p.digest")}
                              || {_f(_LINKS)}, ''::bytea ORDER BY p.case_id::text COLLATE "C")
              FROM spa.case_build_case p
             WHERE p.tenant_id = NEW.tenant_id AND p.build_id = NEW.build_id
               AND p.batch_no = NEW.batch_no), ''::bytea)), 'hex')"""
_SUPERSEDE_DIGEST = f"""encode(sha256(spa.dup_field('SUPERSEDE') || coalesce((
            SELECT string_agg({_f("s.case_id")} || {_f("s.superseded_by")}, ''::bytea
                              ORDER BY s.case_id::text COLLATE "C")
              FROM spa.case_build_supersede s
             WHERE s.tenant_id = NEW.tenant_id AND s.build_id = NEW.build_id
               AND s.batch_no = NEW.batch_no), ''::bytea)), 'hex')"""
_PLAN_DIGEST = f"""encode(sha256({_f("bld.generation")} || coalesce((
            SELECT string_agg({_f("p.batch_no")} || {_f("p.kind")} || {_f("p.items")}
                              || {_f("p.rows")} || {_f("p.items_digest")}, ''::bytea
                              ORDER BY p.batch_no)
              FROM spa.case_build_batch_plan p
             WHERE p.tenant_id = bld.tenant_id AND p.build_id = bld.id), ''::bytea)), 'hex')"""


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
    # A new generation: exactly max + 1, and never while the newest is still open.
    *_plpgsql(
        "guard_case_build",
        """            IF NEW.generation <> coalesce((SELECT max(generation) FROM spa.case_build
                                           WHERE tenant_id = NEW.tenant_id), 0) + 1 THEN
                RAISE EXCEPTION 'case build generation must be the next one';
            END IF;
            IF EXISTS (SELECT 1 FROM spa.case_build b
                        WHERE b.tenant_id = NEW.tenant_id
                          AND b.generation = NEW.generation - 1
                          AND clock_timestamp() < b.started_at
                              + make_interval(secs => b.publish_seconds)
                          AND NOT EXISTS (SELECT 1 FROM spa.case_build_seal s
                                           WHERE s.tenant_id = b.tenant_id
                                             AND s.build_id = b.id)) THEN
                RAISE EXCEPTION 'a case build is in progress';
            END IF;
            RETURN NEW;""",
    ),
    # Every row a build writes: only by the newest, open build.
    *_plpgsql(
        "guard_case_build_open",
        f"""            IF EXISTS (SELECT 1 FROM (SELECT DISTINCT tenant_id, build_id FROM added) a
                        WHERE NOT {_BUILD_OPEN.format(t="a.tenant_id", b="a.build_id")}) THEN
                RAISE EXCEPTION 'case build is not the newest open build';
            END IF;
            RETURN NULL;""",
    ),
    # Batch-tagged rows: never after their batch's receipt.
    *_plpgsql(
        "guard_case_batch_open",
        """            IF EXISTS (SELECT 1 FROM added a JOIN spa.case_build_batch r
                         ON r.tenant_id = a.tenant_id AND r.build_id = a.build_id
                        AND r.batch_no = a.batch_no) THEN
                RAISE EXCEPTION 'case batch is already receipted';
            END IF;
            RETURN NULL;""",
    ),
    # Revision children: never once the revision is sealed.
    *_plpgsql(
        "guard_case_revision_unsealed",
        """            IF EXISTS (SELECT 1 FROM added a JOIN spa.case_revision_seal s
                         ON s.tenant_id = a.tenant_id AND s.case_id = a.case_id
                        AND s.revision_no = a.revision_no) THEN
                RAISE EXCEPTION 'case revision is sealed: nothing can be added';
            END IF;
            RETURN NULL;""",
    ),
    *_plpgsql(
        "require_case_revision_seal",
        """            IF NOT EXISTS (SELECT 1 FROM spa.case_revision_seal s
                            WHERE s.tenant_id = NEW.tenant_id AND s.case_id = NEW.case_id
                              AND s.revision_no = NEW.revision_no) THEN
                RAISE EXCEPTION 'case revision commits only with its seal';
            END IF;
            RETURN NULL;""",
    ),
    # The revision proof, recounted from the stored rows.
    *_plpgsql(
        "guard_case_revision_seal",
        """            SELECT * INTO rev FROM spa.case_revision
             WHERE tenant_id = NEW.tenant_id AND case_id = NEW.case_id
               AND revision_no = NEW.revision_no;
            IF (SELECT (count(*), count(*) FILTER (WHERE disposition = 'CANDIDATE'),
                        count(*) FILTER (WHERE disposition = 'SUPPRESSED_REVERSAL'))
                  FROM spa.case_flag f WHERE f.tenant_id = rev.tenant_id
                   AND f.case_id = rev.case_id AND f.revision_no = rev.revision_no)
               IS DISTINCT FROM (NEW.flags::bigint, rev.candidate_flags::bigint,
                                 rev.suppressed_flags::bigint)
               OR NEW.flags <> rev.candidate_flags + rev.suppressed_flags THEN
                RAISE EXCEPTION 'case revision flags don''t match';
            END IF;
            IF (SELECT (count(*), count(*) FILTER (WHERE role = 'ORIGINAL'),
                        count(*) FILTER (WHERE role = 'ORIGINAL'
                                         AND payment_id = rev.anchor_payment_id),
                        count(*) FILTER (WHERE credit_payment_id IS NOT NULL),
                        count(*) FILTER (WHERE gross <> rev.amount),
                        count(*) FILTER (WHERE contribution <> CASE WHEN role = 'COPY'
                            THEN rev.amount ELSE 0 END - CASE WHEN reversal_status = 'MATCHED'
                            THEN rev.amount ELSE 0 END),
                        coalesce(sum(contribution), 0))
                  FROM spa.case_payment p WHERE p.tenant_id = rev.tenant_id
                   AND p.case_id = rev.case_id AND p.revision_no = rev.revision_no)
               IS DISTINCT FROM (NEW.lines::bigint, 1::bigint, 1::bigint, rev.m::bigint,
                                 0::bigint, 0::bigint, rev.exposure)
               OR NEW.lines <> rev.n THEN
                RAISE EXCEPTION 'case revision lines don''t match';
            END IF;
            -- Every flag endpoint is a member, and every member is an endpoint.
            IF EXISTS (SELECT 1 FROM spa.case_flag f
                        WHERE f.tenant_id = rev.tenant_id AND f.case_id = rev.case_id
                          AND f.revision_no = rev.revision_no
                          AND (NOT EXISTS (SELECT 1 FROM spa.case_payment p
                                    WHERE p.tenant_id = f.tenant_id AND p.case_id = f.case_id
                                      AND p.revision_no = f.revision_no
                                      AND p.payment_id = f.earlier_payment_id)
                            OR NOT EXISTS (SELECT 1 FROM spa.case_payment p
                                    WHERE p.tenant_id = f.tenant_id AND p.case_id = f.case_id
                                      AND p.revision_no = f.revision_no
                                      AND p.payment_id = f.later_payment_id)))
               OR EXISTS (SELECT 1 FROM spa.case_payment p
                           WHERE p.tenant_id = rev.tenant_id AND p.case_id = rev.case_id
                             AND p.revision_no = rev.revision_no
                             AND NOT EXISTS (SELECT 1 FROM spa.case_flag f
                                  WHERE f.tenant_id = p.tenant_id AND f.case_id = p.case_id
                                    AND f.revision_no = p.revision_no
                                    AND p.payment_id IN (f.earlier_payment_id,
                                                         f.later_payment_id))) THEN
                RAISE EXCEPTION 'case revision members and flags don''t match';
            END IF;
            -- A new case's status is the one its first revision's reasons name; later
            -- heads are checked when the case moves to them.
            IF rev.revision_no = 1 AND EXISTS (
                    SELECT 1 FROM spa.review_case c
                     WHERE c.tenant_id = rev.tenant_id AND c.id = rev.case_id
                       AND c.status <> CASE WHEN cardinality(rev.reasons) = 0
                                            THEN 'REVIEW_REQUIRED' ELSE 'INCOMPLETE' END) THEN
                RAISE EXCEPTION 'case status doesn''t match its revision';
            END IF;
            RETURN NEW;""",
        declare="DECLARE rev spa.case_revision;",
    ),
    # Each flag is the stored SPA-09 flag of a run this revision's build pins.
    *_plpgsql(
        "guard_case_flag",
        """            IF EXISTS (
                SELECT 1 FROM added a
                  JOIN spa.case_revision v ON v.tenant_id = a.tenant_id
                   AND v.case_id = a.case_id AND v.revision_no = a.revision_no
                  LEFT JOIN spa.duplicate_flag f ON f.tenant_id = a.tenant_id
                   AND f.run_id = a.run_id AND f.pair_key = a.pair_key
                 WHERE f.pair_key IS NULL
                    OR (a.rule, a.earlier_payment_id, a.later_payment_id, a.disposition,
                        a.reversal_status, a.credit_payment_id, a.severity)
                       IS DISTINCT FROM
                       (f.rule, f.earlier_payment_id, f.later_payment_id, f.disposition,
                        f.reversal_status, f.credit_payment_id, f.severity)
                    OR f.amount <> v.amount
                    OR NOT EXISTS (SELECT 1 FROM spa.case_build_target t
                                    WHERE t.tenant_id = a.tenant_id AND t.build_id = v.build_id
                                      AND t.run_id = a.run_id)) THEN
                RAISE EXCEPTION 'case_flag doesn''t match its pinned flag';
            END IF;
            RETURN NULL;""",
    ),
    # Each line is its payment, at its amount, cited from its own pinned run.
    *_plpgsql(
        "guard_case_payment",
        """            IF EXISTS (
                SELECT 1 FROM added a
                  JOIN spa.case_revision v ON v.tenant_id = a.tenant_id
                   AND v.case_id = a.case_id AND v.revision_no = a.revision_no
                  JOIN spa.payment p ON p.tenant_id = a.tenant_id AND p.id = a.payment_id
                  LEFT JOIN spa.case_build_target t ON t.tenant_id = a.tenant_id
                   AND t.build_id = v.build_id AND t.source = p.source AND t.period = p.period
                  LEFT JOIN spa.duplicate_run r ON r.tenant_id = a.tenant_id
                   AND r.id = a.target_run_id
                  LEFT JOIN spa.duplicate_reversal x ON x.tenant_id = a.tenant_id
                   AND x.run_id = a.target_run_id AND x.payment_id = a.payment_id
                 WHERE a.gross <> p.amount
                    OR t.source IS NULL
                    OR t.run_id IS DISTINCT FROM a.target_run_id
                    OR (a.target_run_id IS NOT NULL AND r.manifest_id <> p.manifest_id)
                    OR (a.reversal_source = 'ROW' AND x.status IS DISTINCT FROM a.reversal_status)
                    OR (a.reversal_source = 'DERIVED' AND x.payment_id IS NOT NULL)) THEN
                RAISE EXCEPTION 'case_payment doesn''t match its pinned evidence';
            END IF;
            RETURN NULL;""",
    ),
    # A projection names its revision's digest.
    *_plpgsql(
        "guard_case_build_case",
        """            IF EXISTS (SELECT 1 FROM added a JOIN spa.case_revision v
                         ON v.tenant_id = a.tenant_id AND v.case_id = a.case_id
                        AND v.revision_no = a.revision_no
                        WHERE v.digest <> a.digest) THEN
                RAISE EXCEPTION 'case projection digest doesn''t match its revision';
            END IF;
            RETURN NULL;""",
    ),
    # A link always points at a case that is already decided.
    *_plpgsql(
        "guard_case_link",
        f"""            IF EXISTS (SELECT 1 FROM added a JOIN spa.review_case c
                         ON c.tenant_id = a.tenant_id AND c.id = a.related_case_id
                        WHERE c.status NOT IN {TERMINAL}) THEN
                RAISE EXCEPTION 'case_link must point at a decided case';
            END IF;
            -- Links go only from an open case to a decided one, so they can't cycle.
            IF EXISTS (SELECT 1 FROM added a JOIN spa.review_case c
                         ON c.tenant_id = a.tenant_id AND c.id = a.case_id
                        WHERE c.status IN {TERMINAL}) THEN
                RAISE EXCEPTION 'a decided case never gains links';
            END IF;
            RETURN NULL;""",
    ),
    # The case lifecycle (design §6, §7.2, §15.3).
    *_plpgsql(
        "guard_review_case",
        f"""            IF TG_OP = 'INSERT' THEN
                IF current_user <> 'spa_worker' OR NEW.status NOT IN ('REVIEW_REQUIRED',
                        'INCOMPLETE') OR NEW.version <> 1 OR NEW.revision_no <> 1
                        OR NEW.superseded_by IS NOT NULL OR NEW.last_decision_id IS NOT NULL
                        OR NOT {_BUILD_OPEN.format(t="NEW.tenant_id", b="NEW.created_build_id")}
                        OR (NEW.origin_case_id IS NOT NULL AND NOT EXISTS (
                            SELECT 1 FROM spa.review_case o
                              JOIN spa.case_build ob ON ob.tenant_id = o.tenant_id
                               AND ob.id = o.created_build_id
                              JOIN spa.case_build nb ON nb.tenant_id = NEW.tenant_id
                               AND nb.id = NEW.created_build_id
                             WHERE o.tenant_id = NEW.tenant_id AND o.id = NEW.origin_case_id
                               AND ob.generation < nb.generation)) THEN
                    RAISE EXCEPTION 'review_case insert refused';
                END IF;
                RETURN NEW;
            END IF;
            IF OLD.status IN {TERMINAL} THEN
                RAISE EXCEPTION 'a decided case never changes';
            END IF;
            IF (NEW.id, NEW.case_key, NEW.case_type, NEW.family, NEW.origin_case_id,
                NEW.created_build_id, NEW.created_at, NEW.restricted_class)
               IS DISTINCT FROM (OLD.id, OLD.case_key, OLD.case_type, OLD.family,
                OLD.origin_case_id, OLD.created_build_id, OLD.created_at,
                OLD.restricted_class) THEN
                RAISE EXCEPTION 'review_case identity never changes';
            END IF;
            IF current_user = 'spa_app' THEN
                IF current_setting('app.auth_mode', true) IS DISTINCT FROM 'member'
                   OR NEW.last_decision_id IS NULL
                   OR NEW.last_decision_id IS NOT DISTINCT FROM OLD.last_decision_id
                   OR NEW.version <> OLD.version + 1
                   OR (NEW.revision_no, NEW.superseded_by) IS DISTINCT FROM
                      (OLD.revision_no, OLD.superseded_by)
                   OR OLD.status <> 'REVIEW_REQUIRED'
                   OR NOT EXISTS (
                        SELECT 1 FROM spa.review_decision d
                         WHERE d.tenant_id = NEW.tenant_id AND d.id = NEW.last_decision_id
                           AND d.case_id = NEW.id AND d.case_version = OLD.version
                           AND d.revision_no = OLD.revision_no
                           AND NEW.status = coalesce({_DECIDED.format(d="d.decision")},
                                                     'REVIEW_REQUIRED')) THEN
                    RAISE EXCEPTION 'a case moves only with its decision';
                END IF;
                RETURN NEW;
            END IF;
            IF current_user <> 'spa_worker'
               OR NOT {_BUILD_OPEN.format(t="NEW.tenant_id", b=_NEWEST)}
               OR NEW.last_decision_id IS DISTINCT FROM OLD.last_decision_id
               OR NEW.status IN {TERMINAL}
               OR NEW.version <> OLD.version + 1
               OR (OLD.status = 'SUPERSEDED' AND OLD.superseded_by IS NOT NULL) THEN
                RAISE EXCEPTION 'review_case change refused';
            END IF;
            IF NEW.superseded_by IS DISTINCT FROM OLD.superseded_by THEN
                -- Set once, to an active (open, unsuperseded) case of the same family.
                IF OLD.superseded_by IS NOT NULL OR NEW.status <> 'SUPERSEDED'
                   OR NEW.revision_no <> OLD.revision_no
                   OR NOT EXISTS (SELECT 1 FROM spa.review_case t
                                   WHERE t.tenant_id = NEW.tenant_id
                                     AND t.id = NEW.superseded_by
                                     AND t.status IN ('REVIEW_REQUIRED',
                                                      'INCOMPLETE')) THEN
                    RAISE EXCEPTION 'superseded_by refused';
                END IF;
                RETURN NEW;
            END IF;
            IF NEW.status = 'SUPERSEDED' THEN
                IF NEW.revision_no <> OLD.revision_no OR OLD.status = 'SUPERSEDED' THEN
                    RAISE EXCEPTION 'supersession refused';
                END IF;
                RETURN NEW;
            END IF;
            -- A new head: the next revision, sealed, of the newest build, and the status
            -- its reasons name.
            IF NEW.revision_no <> OLD.revision_no + 1 OR NOT EXISTS (
                    SELECT 1 FROM spa.case_revision v
                      JOIN spa.case_revision_seal s ON s.tenant_id = v.tenant_id
                       AND s.case_id = v.case_id AND s.revision_no = v.revision_no
                     WHERE v.tenant_id = NEW.tenant_id AND v.case_id = NEW.id
                       AND v.revision_no = NEW.revision_no
                       AND NEW.status = CASE WHEN cardinality(v.reasons) = 0
                                             THEN 'REVIEW_REQUIRED' ELSE 'INCOMPLETE' END
                       AND {_BUILD_OPEN.format(t="v.tenant_id", b="v.build_id")}) THEN
                RAISE EXCEPTION 'review_case revision change refused';
            END IF;
            RETURN NEW;""",
    ),
    # A decision binds to the locked, actual, decidable state and the current build.
    *_plpgsql(
        "guard_review_decision",
        f"""            IF current_user <> 'spa_app'
               OR current_setting('app.auth_mode', true) IS DISTINCT FROM 'member'
               OR NEW.actor_oid IS DISTINCT FROM
                  NULLIF(current_setting('app.auth_oid', true), '')::uuid
               OR NEW.actor_directory IS DISTINCT FROM
                  NULLIF(current_setting('app.auth_tid', true), '')::uuid THEN
                RAISE EXCEPTION 'only the signed-in person decides';
            END IF;
            -- The tenant's case lock, shared, before the row: the same order as every
            -- build and decision path (spa.db.cases.case_lock_key computes the same key).
            PERFORM pg_advisory_xact_lock_shared({_CASE_LOCK_KEY.format(t="NEW.tenant_id")});
            SELECT * INTO cas FROM spa.review_case
             WHERE tenant_id = NEW.tenant_id AND id = NEW.case_id FOR UPDATE;
            IF NOT FOUND OR cas.status <> 'REVIEW_REQUIRED' OR cas.version <> NEW.case_version
               OR cas.revision_no <> NEW.revision_no
               OR NEW.build_id IS DISTINCT FROM
                  (SELECT e.build_id FROM spa.case_evidence_state() e) THEN
                RAISE EXCEPTION 'decision must cite the case as it stands on current evidence';
            END IF;
            RETURN NEW;""",
        declare="DECLARE cas spa.review_case;",
    ),
    # At commit: the case moved to exactly this decision.
    *_plpgsql(
        "require_decision_transition",
        """            IF NOT EXISTS (SELECT 1 FROM spa.review_case c
                            WHERE c.tenant_id = NEW.tenant_id AND c.id = NEW.case_id
                              AND c.last_decision_id = NEW.id
                              AND c.version = NEW.case_version + 1) THEN
                RAISE EXCEPTION 'a decision commits only with its case transition';
            END IF;
            RETURN NULL;""",
    ),
    # The receipt: its batch's rows recompute to the planned digest.
    *_plpgsql(
        "guard_case_build_batch",
        f"""            SELECT * INTO plan_row FROM spa.case_build_batch_plan
             WHERE tenant_id = NEW.tenant_id AND build_id = NEW.build_id
               AND batch_no = NEW.batch_no;
            IF NOT {_BUILD_OPEN.format(t="NEW.tenant_id", b="NEW.build_id")}
               OR NEW.items_digest <> plan_row.items_digest
               OR plan_row.items_digest <> (CASE plan_row.kind WHEN 'COMPONENT'
                                    THEN {_COMPONENT_DIGEST} ELSE {_SUPERSEDE_DIGEST} END)
               OR plan_row.items <> (CASE plan_row.kind
                    WHEN 'COMPONENT' THEN (SELECT count(*) FROM spa.case_build_case x
                        WHERE x.tenant_id = NEW.tenant_id AND x.build_id = NEW.build_id
                          AND x.batch_no = NEW.batch_no)
                    ELSE (SELECT count(*) FROM spa.case_build_supersede x
                        WHERE x.tenant_id = NEW.tenant_id AND x.build_id = NEW.build_id
                          AND x.batch_no = NEW.batch_no) END) THEN
                RAISE EXCEPTION 'case batch doesn''t match its plan';
            END IF;
            RETURN NEW;""",
        declare="DECLARE plan_row spa.case_build_batch_plan;",
    ),
    # The build proof: every planned batch receipted, the plan digest and totals
    # recomputed, one case per payment per family, and the target set still current.
    *_plpgsql(
        "guard_case_build_seal",
        f"""            SELECT * INTO bld FROM spa.case_build
             WHERE tenant_id = NEW.tenant_id AND id = NEW.build_id;
            IF NOT {_BUILD_OPEN.format(t="NEW.tenant_id", b="NEW.build_id")} THEN
                RAISE EXCEPTION 'case build is not the newest open build';
            END IF;
            IF {_PLAN_DIGEST} <> bld.plan_digest
               OR (SELECT count(*) FROM spa.case_build_batch_plan p
                    WHERE p.tenant_id = bld.tenant_id AND p.build_id = bld.id) <> bld.batches
               OR EXISTS (SELECT 1 FROM spa.case_build_batch_plan p
                           WHERE p.tenant_id = bld.tenant_id AND p.build_id = bld.id
                             AND (p.batch_no > bld.batches OR NOT EXISTS (
                                  SELECT 1 FROM spa.case_build_batch r
                                   WHERE r.tenant_id = p.tenant_id AND r.build_id = p.build_id
                                     AND r.batch_no = p.batch_no))) THEN
                RAISE EXCEPTION 'case build batches don''t match its plan';
            END IF;
            IF (SELECT count(*) FROM spa.case_build_target t
                 WHERE t.tenant_id = bld.tenant_id AND t.build_id = bld.id) <> bld.targets
               OR (SELECT count(*) FROM spa.case_build_case x
                    WHERE x.tenant_id = bld.tenant_id AND x.build_id = bld.id) <> bld.projections
               OR (SELECT count(*) FROM spa.case_link x
                    WHERE x.tenant_id = bld.tenant_id AND x.build_id = bld.id) <> bld.links
               OR (SELECT count(*) FROM spa.case_build_supersede x
                    WHERE x.tenant_id = bld.tenant_id AND x.build_id = bld.id) <> bld.supersessions
               OR (SELECT count(*) FROM spa.review_case x
                    WHERE x.tenant_id = bld.tenant_id AND x.created_build_id = bld.id)
                  <> bld.new_cases
               OR (SELECT count(*) FROM spa.case_revision x
                    WHERE x.tenant_id = bld.tenant_id AND x.build_id = bld.id) <> bld.revisions
               OR (SELECT count(*) FROM spa.case_build_target t
                    WHERE t.tenant_id = bld.tenant_id AND t.build_id = bld.id
                      AND t.run_id IS NULL) <> NEW.gap_targets THEN
                RAISE EXCEPTION 'case build totals don''t match its rows';
            END IF;
            IF EXISTS (SELECT 1 FROM spa.case_build_case x
                         JOIN spa.case_payment p ON p.tenant_id = x.tenant_id
                          AND p.case_id = x.case_id AND p.revision_no = x.revision_no
                        WHERE x.tenant_id = bld.tenant_id AND x.build_id = bld.id
                        GROUP BY p.family, p.payment_id HAVING count(*) > 1) THEN
                RAISE EXCEPTION 'a payment is in two cases of one family';
            END IF;
            -- The cases themselves: each projection is its case's head, each supersession
            -- happened as planned, and no open case is left unprojected.
            IF EXISTS (SELECT 1 FROM spa.case_build_case x JOIN spa.review_case c
                         ON c.tenant_id = x.tenant_id AND c.id = x.case_id
                        WHERE x.tenant_id = bld.tenant_id AND x.build_id = bld.id
                          AND x.revision_no <> c.revision_no)
               OR EXISTS (SELECT 1 FROM spa.case_build_supersede x JOIN spa.review_case c
                         ON c.tenant_id = x.tenant_id AND c.id = x.case_id
                        WHERE x.tenant_id = bld.tenant_id AND x.build_id = bld.id
                          AND (c.status <> 'SUPERSEDED'
                               OR c.superseded_by IS DISTINCT FROM x.superseded_by))
               OR EXISTS (SELECT 1 FROM spa.review_case c
                        WHERE c.tenant_id = bld.tenant_id
                          AND c.status IN ('REVIEW_REQUIRED', 'INCOMPLETE')
                          AND NOT EXISTS (SELECT 1 FROM spa.case_build_case x
                                WHERE x.tenant_id = c.tenant_id AND x.build_id = bld.id
                                  AND x.case_id = c.id)) THEN
                RAISE EXCEPTION 'case build projections or supersessions don''t match the cases';
            END IF;
            IF NOT {_TARGETS_CURRENT.format(t="bld.tenant_id", b="bld.id")} THEN
                RAISE EXCEPTION 'case build targets aren''t current';
            END IF;
            RETURN NEW;""",
        declare="DECLARE bld spa.case_build;",
    ),
    *_plpgsql(
        "audit_case_build_seal",
        """            INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action,
                object_type, object_id, outcome, before_state, after_state)
            VALUES (NEW.tenant_id, 'SERVICE', 'service:cases', 'case.build_sealed',
                'case_build', NEW.build_id, 'SUCCEEDED', 'UNSEALED', 'SEALED');
            RETURN NULL;""",
    ),
]


def _statement(table: str, name: str, function: str) -> str:
    return (
        f"CREATE TRIGGER {table}_{name} AFTER INSERT ON spa.{table} "
        f"REFERENCING NEW TABLE AS added FOR EACH STATEMENT EXECUTE FUNCTION spa.{function}()"
    )


TRIGGERS = [
    "CREATE TRIGGER case_build_next BEFORE INSERT ON spa.case_build "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_case_build()",
    *(
        _statement(t, "0_open", "guard_case_build_open")
        for t in (
            "case_build_target",
            "case_build_batch_plan",
            "case_revision",
            "case_build_case",
            "case_link",
            "case_build_supersede",
        )
    ),
    *(
        _statement(t, "1_batch_open", "guard_case_batch_open")
        for t in ("case_build_case", "case_link", "case_build_supersede")
    ),
    *(
        _statement(t, "0_unsealed", "guard_case_revision_unsealed")
        for t in ("case_flag", "case_payment")
    ),
    _statement("case_flag", "matches", "guard_case_flag"),
    _statement("case_payment", "matches", "guard_case_payment"),
    _statement("case_build_case", "matches", "guard_case_build_case"),
    _statement("case_link", "decided", "guard_case_link"),
    "CREATE CONSTRAINT TRIGGER case_revision_sealed AFTER INSERT ON spa.case_revision "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION spa.require_case_revision_seal()",
    "CREATE TRIGGER case_revision_seal_proof BEFORE INSERT ON spa.case_revision_seal "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_case_revision_seal()",
    "CREATE TRIGGER review_case_lifecycle BEFORE INSERT OR UPDATE ON spa.review_case "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_review_case()",
    "CREATE TRIGGER review_decision_binds BEFORE INSERT ON spa.review_decision "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_review_decision()",
    "CREATE CONSTRAINT TRIGGER review_decision_transition AFTER INSERT ON spa.review_decision "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW "
    "EXECUTE FUNCTION spa.require_decision_transition()",
    "CREATE TRIGGER case_build_batch_proof BEFORE INSERT ON spa.case_build_batch "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_case_build_batch()",
    "CREATE TRIGGER case_build_seal_proof BEFORE INSERT ON spa.case_build_seal "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_case_build_seal()",
    "CREATE TRIGGER case_build_seal_audit AFTER INSERT ON spa.case_build_seal "
    "FOR EACH ROW EXECUTE FUNCTION spa.audit_case_build_seal()",
]

INSERT_ONLY = (
    "case_build", "case_build_target", "case_build_batch_plan", "case_revision",
    "case_revision_seal", "case_flag", "case_payment", "case_build_case", "case_link",
    "case_build_supersede", "case_build_batch", "case_build_seal", "review_decision",
)  # fmt: skip
TABLE_NAMES = ("review_case", *INSERT_ONLY)
CLASSIFIED = (
    "review_case", "case_revision", "case_flag", "case_payment", "case_build_case",
    "case_link", "review_decision",
)  # fmt: skip

# The currency role reads exactly these columns, and only through the function.
CURRENCY_READS = {
    "import_run": "tenant_id, source, period, manifest_id, observation_seq",
    "source_manifest": "tenant_id, id, status, raw_disposition",
    "supplier_resolution": "tenant_id, manifest_id, rule_version, rule_fingerprint",
    "duplicate_run": "tenant_id, id, source, period, manifest_id",
    "duplicate_run_slot": "tenant_id, run_id, source, period, state, manifest_id, rule_fingerprint",
    "duplicate_run_seal": "tenant_id, run_id",
    "case_build": "tenant_id, id, generation",
    "case_build_target": "tenant_id, build_id, source, period, version_state, manifest_id, "
    "resolution_fingerprint, run_id",
    "case_build_seal": "tenant_id, build_id",
}
CURRENCY_VIEWS = ("month_current_version", "month_supplier_coverage")

FUNCTION = f"""CREATE FUNCTION spa.case_evidence_state()
        RETURNS TABLE (generation bigint, build_id uuid, state text)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path = pg_catalog AS $$
        WITH t AS (
            SELECT {CURRENT_TENANT} AS id
             WHERE current_setting('app.auth_mode', true) IN ('member', 'service')
               AND {CURRENT_TENANT} IS NOT NULL),
        b AS (
            SELECT cb.tenant_id, cb.id, cb.generation FROM spa.case_build cb, t
             WHERE cb.tenant_id = t.id ORDER BY cb.generation DESC LIMIT 1)
        SELECT b.generation,
               CASE WHEN s.build_id IS NOT NULL
                     AND {_TARGETS_CURRENT.format(t="b.tenant_id", b="b.id")} THEN b.id END,
               CASE WHEN b.id IS NULL THEN 'NONE'
                    WHEN s.build_id IS NULL THEN 'REBUILDING'
                    WHEN {_TARGETS_CURRENT.format(t="b.tenant_id", b="b.id")} THEN 'CURRENT'
                    ELSE 'STALE' END
          FROM t LEFT JOIN b ON true
          LEFT JOIN spa.case_build_seal s ON s.tenant_id = b.tenant_id AND s.build_id = b.id
    $$"""

CURRENCY = [
    "GRANT USAGE ON SCHEMA spa TO spa_case_currency",
    *(
        f"GRANT SELECT ({cols}) ON spa.{t} TO spa_case_currency"
        for t, cols in CURRENCY_READS.items()
    ),
    *(f"GRANT SELECT ON spa.{v} TO spa_case_currency" for v in CURRENCY_VIEWS),
    *(
        f"CREATE POLICY case_currency_read ON spa.{t} AS PERMISSIVE FOR SELECT "
        f"TO spa_case_currency USING (tenant_id = {CURRENT_TENANT})"
        for t in CURRENCY_READS
    ),
    FUNCTION,
    "REVOKE ALL ON FUNCTION spa.case_evidence_state() FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION spa.case_evidence_state() TO spa_app, spa_worker",
    # Hand the function to its NOLOGIN owner (the 0001 pattern).
    "GRANT CREATE ON SCHEMA spa TO spa_case_currency",
    "ALTER FUNCTION spa.case_evidence_state() OWNER TO spa_case_currency",
    "REVOKE CREATE ON SCHEMA spa FROM spa_case_currency",
]

VIEWS = [
    # Case members' published payment details, version-pinned; payment's own engagement
    # policy and the case policies both apply to the reader.
    """CREATE VIEW spa.case_evidence_payment WITH (security_invoker = true) AS
        SELECT cp.tenant_id, cp.case_id, cp.revision_no, cp.payment_id, p.source, p.period,
               p.record_number, p.payment_date, p.amount, p.supplier_name, p.reference,
               p.expense_type
          FROM spa.case_payment cp
          JOIN spa.payment p ON p.tenant_id = cp.tenant_id AND p.id = cp.payment_id""",
]

WORKER_INSERTS = {
    "case_build": (
        "tenant_id, id, generation, publish_seconds, target_digest, case_state_digest, "
        "plan_digest, targets, batches, projections, new_cases, revisions, links, supersessions"
    ),
    "case_build_target": (
        "tenant_id, build_id, source, period, version_state, manifest_id, "
        "resolution_fingerprint, run_id"
    ),
    "case_build_batch_plan": "tenant_id, build_id, batch_no, kind, items, rows, items_digest",
    "review_case": (
        "tenant_id, id, case_key, case_type, family, status, version, revision_no, "
        "origin_case_id, created_build_id, restricted_class"
    ),
    "case_revision": (
        "tenant_id, case_id, revision_no, family, build_id, anchor_payment_id, grouping_key, "
        "amount, n, m, candidate_flags, suppressed_flags, severity, reasons, exposure, digest, "
        "restricted_class"
    ),
    "case_revision_seal": "tenant_id, case_id, revision_no, flags, lines",
    "case_flag": (
        "tenant_id, case_id, revision_no, family, run_id, pair_key, rule, earlier_payment_id, "
        "later_payment_id, disposition, reversal_status, credit_payment_id, severity, "
        "restricted_class"
    ),
    "case_payment": (
        "tenant_id, case_id, revision_no, family, payment_id, role, gross, target_run_id, "
        "reversal_source, reversal_row_run_id, reversal_status, credit_payment_id, "
        "contribution, restricted_class"
    ),
    "case_build_case": (
        "tenant_id, build_id, batch_no, case_id, revision_no, family, digest, restricted_class"
    ),
    "case_link": (
        "tenant_id, case_id, related_case_id, family, build_id, batch_no, restricted_class"
    ),
    "case_build_supersede": "tenant_id, build_id, batch_no, case_id, superseded_by",
    "case_build_batch": "tenant_id, build_id, batch_no, items_digest",
    "case_build_seal": (
        "tenant_id, build_id, aggregate, components, incomplete_components, gap_targets"
    ),
}
WORKER_CASE_UPDATE = "status, version, revision_no, superseded_by, updated_at"
APP_DECISION_INSERT = (
    "tenant_id, id, case_id, case_version, revision_no, build_id, decision, actor_directory, "
    "actor_oid, actor_pseudonym, actor_role, label_source, label_kind, rule_fingerprint, "
    "idempotency_key, request_digest, restricted_class"
)
APP_CASE_UPDATE = "status, version, last_decision_id, updated_at"
APP_READS = (
    "review_case", "case_revision", "case_flag", "case_payment", "case_build_case",
    "case_link", "review_decision", "case_build", "case_build_seal", "case_build_target",
)  # fmt: skip

GRANTS = [
    *(f"GRANT SELECT, INSERT ({c}) ON spa.{t} TO spa_worker" for t, c in WORKER_INSERTS.items()),
    "GRANT SELECT ON spa.review_decision TO spa_worker",
    f"GRANT UPDATE ({WORKER_CASE_UPDATE}) ON spa.review_case TO spa_worker",
    *(f"GRANT SELECT ON spa.{t} TO spa_app" for t in APP_READS),
    f"GRANT INSERT ({APP_DECISION_INSERT}) ON spa.review_decision TO spa_app",
    f"GRANT UPDATE ({APP_CASE_UPDATE}) ON spa.review_case TO spa_app",
    "GRANT SELECT ON spa.case_evidence_payment TO spa_app",
]

_KEEP = [
    f"ALTER TABLE spa.{t} ADD CONSTRAINT {t}_downgrade_refused CHECK (false)" for t in TABLE_NAMES
]
_FUNCTIONS = (
    "guard_case_build", "guard_case_build_open", "guard_case_batch_open",
    "guard_case_revision_unsealed", "require_case_revision_seal", "guard_case_revision_seal",
    "guard_case_flag", "guard_case_payment", "guard_case_build_case", "guard_case_link",
    "guard_review_case", "guard_review_decision", "require_decision_transition",
    "guard_case_build_batch", "guard_case_build_seal", "audit_case_build_seal",
)  # fmt: skip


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
    """Add the case tables, their guards, the currency function, the view and grants."""
    security: list[str] = []
    for name in TABLE_NAMES:
        security += [
            *forced_rls(f"spa.{name}"),
            tenant_policy(f"spa.{name}"),
            MEMBER_ONLY.format(t=name),
        ]
    security += [classification_policy(f"spa.{name}") for name in CLASSIFIED]
    immutable = [s for name in INSERT_ONLY for s in _immutable(name)]
    immutable += [
        "CREATE TRIGGER review_case_no_delete BEFORE DELETE ON spa.review_case "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        "CREATE TRIGGER review_case_no_truncate BEFORE TRUNCATE ON spa.review_case "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]
    _execute([*TABLES, *security, *CURRENCY, *GUARDS, *TRIGGERS, *immutable, *VIEWS, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse while any case row exists."""
    _execute(
        [
            *_KEEP,
            "DROP VIEW spa.case_evidence_payment",
            "ALTER TABLE spa.review_case DROP CONSTRAINT review_case_last_decision",
            "ALTER TABLE spa.review_case DROP CONSTRAINT review_case_head",
            "DROP TABLE " + ", ".join(f"spa.{t}" for t in TABLE_NAMES),
            *(f"DROP FUNCTION spa.{f}()" for f in _FUNCTIONS),
            # Only the owner can drop the function; the migrator enters it briefly.
            "SET ROLE spa_case_currency",
            "DROP FUNCTION spa.case_evidence_state()",
            "RESET ROLE",
            *(
                f"DROP POLICY case_currency_read ON spa.{t}"
                for t in CURRENCY_READS
                if not t.startswith("case_")
            ),
            *(
                f"REVOKE ALL ON spa.{t} FROM spa_case_currency"
                for t in CURRENCY_READS
                if not t.startswith("case_")
            ),
            *(f"REVOKE ALL ON spa.{v} FROM spa_case_currency" for v in CURRENCY_VIEWS),
            "REVOKE USAGE ON SCHEMA spa FROM spa_case_currency",
            "ALTER TABLE spa.duplicate_flag DROP CONSTRAINT duplicate_flag_class_key",
        ]
    )
