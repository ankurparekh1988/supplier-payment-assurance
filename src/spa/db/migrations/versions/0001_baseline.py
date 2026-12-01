"""Baseline: tenancy, identity, outbox metadata and audit, under forced RLS.

Revision ID: 0001
Revises: (none)

Every tenant table carries ``tenant_id``, a ``(tenant_id, ...)`` key that composite
foreign keys target, and forced row-level security. Grants are the minimum for what
exists now; later PRs add their own with their tables.
"""

from alembic import op

from spa.db.rls import forced_rls, tenant_policy

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

TENANT_TABLES = (
    "spa.engagement",
    "spa.membership_subject",
    "spa.membership",
    "spa.outbox",
    "spa.processed_event",
    "spa.poison_obligation",
    "spa.audit_event",
)
FR24_ROLES = (
    "ap_clerk",
    "ap_approver",
    "assurance_analyst",
    "compliance_reviewer",
    "auditor",
    "admin",
)
_AUTH_OID = "NULLIF(current_setting('app.auth_oid', true), '')::uuid"
_AUTH_TID = "NULLIF(current_setting('app.auth_tid', true), '')::uuid"
_ROLE_LIST = ", ".join(f"'{role}'" for role in FR24_ROLES)

TABLES = [
    # Shared configuration: no business data, read through column grants only.
    """CREATE TABLE spa.tenant (
        id uuid PRIMARY KEY,
        status text NOT NULL CHECK (status IN ('ACTIVE', 'SUSPENDED')),
        created_at timestamptz NOT NULL DEFAULT now()
    )""",
    # Classes reach policies comma-joined, so each must be a plain identifier; the
    # element count must survive the join and split (no class may contain a comma).
    """CREATE TABLE spa.engagement (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        period_start date NOT NULL,
        period_end date NOT NULL,
        record_classes text[] NOT NULL,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, id),
        CHECK (period_start <= period_end),
        CHECK (cardinality(record_classes) > 0
               AND array_position(record_classes, NULL) IS NULL
               AND array_to_string(record_classes, ',') ~ '^[a-z][a-z0-9_]*(,[a-z][a-z0-9_]*)*$'
               AND cardinality(string_to_array(array_to_string(record_classes, ','), ','))
                   = cardinality(record_classes))
    )""",
    # One kind per subject per tenant: concurrent MEMBER and AUDITOR grants collide on
    # this primary key, so exactly one commits (architecture 5.5).
    """CREATE TABLE spa.membership_subject (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        subject_oid uuid NOT NULL,
        kind text NOT NULL CHECK (kind IN ('MEMBER', 'AUDITOR')),
        created_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id, subject_oid),
        UNIQUE (tenant_id, subject_oid, kind)
    )""",
    f"""CREATE TABLE spa.membership (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        subject_oid uuid NOT NULL,
        directory_tid uuid NOT NULL,
        kind text NOT NULL,
        role text NOT NULL CHECK (role IN ({_ROLE_LIST})),
        engagement_id uuid,
        granted_at timestamptz NOT NULL DEFAULT now(),
        revoked_at timestamptz,
        UNIQUE (tenant_id, id),
        CHECK ((role = 'auditor') = (kind = 'AUDITOR')),
        CHECK ((kind = 'AUDITOR') = (engagement_id IS NOT NULL)),
        CHECK (revoked_at IS NULL OR revoked_at >= granted_at),
        FOREIGN KEY (tenant_id, subject_oid, kind)
            REFERENCES spa.membership_subject (tenant_id, subject_oid, kind),
        FOREIGN KEY (tenant_id, engagement_id) REFERENCES spa.engagement (tenant_id, id)
    )""",
    """CREATE UNIQUE INDEX membership_one_active_role
        ON spa.membership (tenant_id, subject_oid, role) WHERE revoked_at IS NULL""",
    # Envelope metadata only (architecture 8.2-8.6). The business payload stays in
    # tenant tables; subject_id and the actor are the task's trusted references. A human
    # actor is identified as a membership is: oid within its directory (tid).
    """CREATE TABLE spa.outbox (
        id uuid PRIMARY KEY,
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        event_type text NOT NULL CHECK (event_type ~ '^[a-z][a-z0-9_]{0,62}$'),
        dedup_key text NOT NULL CHECK (dedup_key ~ '^[A-Za-z0-9:._-]{1,200}$'),
        subject_id uuid,
        actor_kind text NOT NULL CHECK (actor_kind IN ('HUMAN', 'SERVICE')),
        actor_oid uuid,
        actor_directory_tid uuid,
        actor_service text CHECK (actor_service ~ '^[a-z][a-z0-9_]{0,62}$'),
        status text NOT NULL DEFAULT 'PENDING'
            CHECK (status IN ('PENDING', 'PUBLISHED', 'DONE', 'DEAD', 'POISONED')),
        outcome text CHECK (outcome IN ('actor_revoked', 'unauthorized')),
        lease_owner text,
        lease_gen bigint NOT NULL DEFAULT 0 CHECK (lease_gen >= 0),
        lease_until timestamptz,
        failure_count integer NOT NULL DEFAULT 0 CHECK (failure_count >= 0),
        publish_count integer NOT NULL DEFAULT 0 CHECK (publish_count >= 0),
        last_published_at timestamptz,
        replay_count integer NOT NULL DEFAULT 0 CHECK (replay_count >= 0),
        replayed_by uuid,
        created_at timestamptz NOT NULL DEFAULT now(),
        UNIQUE (tenant_id, id),
        UNIQUE (tenant_id, dedup_key),
        UNIQUE (tenant_id, id, dedup_key),
        CHECK ((actor_kind = 'HUMAN') = (actor_oid IS NOT NULL)),
        CHECK ((actor_oid IS NULL) = (actor_directory_tid IS NULL)),
        CHECK ((actor_kind = 'SERVICE') = (actor_service IS NOT NULL)),
        CHECK (outcome IS NULL OR status = 'DONE'),
        CHECK ((lease_owner IS NULL) = (lease_until IS NULL)),
        CHECK ((replay_count = 0) = (replayed_by IS NULL))
    )""",
    """CREATE INDEX outbox_unfinished ON spa.outbox (created_at)
        WHERE status IN ('PENDING', 'PUBLISHED')""",
    """CREATE INDEX outbox_terminal ON spa.outbox (created_at)
        WHERE status IN ('DONE', 'POISONED')""",
    # The dedup key must be the outbox row's own key, in the same tenant.
    """CREATE TABLE spa.processed_event (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        dedup_key text NOT NULL,
        outbox_id uuid NOT NULL,
        processed_at timestamptz NOT NULL DEFAULT now(),
        PRIMARY KEY (tenant_id, dedup_key),
        UNIQUE (tenant_id, outbox_id),
        FOREIGN KEY (tenant_id, outbox_id, dedup_key)
            REFERENCES spa.outbox (tenant_id, id, dedup_key)
    )""",
    # Keyed by the replay generation (E1.5). Deliberately no foreign key to the
    # outbox's current replay_count, which moves on after a replay.
    """CREATE TABLE spa.poison_obligation (
        outbox_id uuid NOT NULL,
        replay_count integer NOT NULL CHECK (replay_count >= 0),
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        created_at timestamptz NOT NULL DEFAULT now(),
        published_at timestamptz,
        PRIMARY KEY (outbox_id, replay_count),
        FOREIGN KEY (tenant_id, outbox_id) REFERENCES spa.outbox (tenant_id, id)
    )""",
    """CREATE INDEX poison_obligation_unpublished ON spa.poison_obligation (created_at)
        WHERE published_at IS NULL""",
    # FR-16: minimal, bounded identifiers only; no free text, names or raw payloads.
    # The database sets id and occurred_at; runtime roles can't supply them.
    """CREATE TABLE spa.audit_event (
        id uuid PRIMARY KEY DEFAULT gen_random_uuid(),
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        occurred_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        actor_kind text NOT NULL CHECK (actor_kind IN ('HUMAN', 'SERVICE', 'SYSTEM')),
        actor_pseudonym text NOT NULL CHECK (actor_pseudonym ~ '^[A-Za-z0-9:_-]{1,64}$'),
        action text NOT NULL CHECK (action ~ '^[a-z][a-z0-9_.]{0,63}$'),
        object_type text NOT NULL CHECK (object_type ~ '^[a-z][a-z0-9_]{0,63}$'),
        object_id uuid,
        outcome text NOT NULL CHECK (outcome IN ('SUCCEEDED', 'REFUSED', 'FAILED')),
        reason text CHECK (reason ~ '^[a-z][a-z0-9_]{0,63}$'),
        correlation_id uuid,
        before_state text CHECK (before_state ~ '^[A-Z][A-Z0-9_]{0,63}$'),
        after_state text CHECK (after_state ~ '^[A-Z][A-Z0-9_]{0,63}$'),
        UNIQUE (tenant_id, id)
    )""",
    "CREATE INDEX audit_event_by_time ON spa.audit_event (tenant_id, occurred_at)",
]

POLICIES = [
    # The dispatcher's intentional cross-tenant reach: metadata columns only (5.4).
    # Column grants below decide what it can see and change.
    "CREATE POLICY dispatcher_read ON spa.outbox AS PERMISSIVE FOR SELECT "
    "TO spa_dispatcher USING (true)",
    "CREATE POLICY dispatcher_publish ON spa.outbox AS PERMISSIVE FOR UPDATE "
    "TO spa_dispatcher USING (true) WITH CHECK (true)",
    "CREATE POLICY dispatcher_read ON spa.processed_event AS PERMISSIVE FOR SELECT "
    "TO spa_dispatcher USING (true)",
    "CREATE POLICY dispatcher_read ON spa.poison_obligation AS PERMISSIVE FOR SELECT "
    "TO spa_dispatcher USING (true)",
    "CREATE POLICY dispatcher_mark ON spa.poison_obligation AS PERMISSIVE FOR UPDATE "
    "TO spa_dispatcher USING (true) WITH CHECK (true)",
    # The bootstrap owner sees only the token subject's own active rows, whatever
    # tenant the caller selected (6.2). Not the tenant policy: that would widen it.
    "CREATE POLICY auth_bootstrap ON spa.membership AS PERMISSIVE FOR SELECT "
    f"TO spa_auth_owner USING (revoked_at IS NULL AND subject_oid = {_AUTH_OID} "
    f"AND directory_tid = {_AUTH_TID})",
]

GRANTS = [
    "GRANT USAGE ON SCHEMA spa TO spa_app, spa_worker, spa_dispatcher, spa_auth_owner",
    "GRANT USAGE ON SCHEMA auth TO spa_app, spa_worker",
    "GRANT SELECT (id, status) ON spa.tenant TO spa_app, spa_worker, spa_dispatcher",
    "GRANT SELECT ON spa.engagement, spa.membership_subject, spa.membership TO spa_app, spa_worker",
    # Inserts state the envelope and its trusted references; status, lease, counters
    # and created_at take their defaults.
    "GRANT INSERT (id, tenant_id, event_type, dedup_key, subject_id, actor_kind, actor_oid, "
    "actor_directory_tid, actor_service) ON spa.outbox TO spa_app, spa_worker",
    "GRANT SELECT ON spa.outbox TO spa_worker",
    "GRANT SELECT (id, tenant_id, event_type, dedup_key, status, lease_owner, lease_gen, "
    "lease_until, failure_count, publish_count, last_published_at, replay_count, created_at) "
    "ON spa.outbox TO spa_dispatcher",
    "GRANT UPDATE (status, last_published_at, publish_count) ON spa.outbox TO spa_dispatcher",
    "GRANT SELECT, INSERT (tenant_id, dedup_key, outbox_id) ON spa.processed_event TO spa_worker",
    "GRANT SELECT (dedup_key) ON spa.processed_event TO spa_dispatcher",
    "GRANT SELECT (outbox_id, replay_count, tenant_id, created_at, published_at) "
    "ON spa.poison_obligation TO spa_dispatcher",
    "GRANT UPDATE (published_at) ON spa.poison_obligation TO spa_dispatcher",
    "GRANT SELECT, INSERT (tenant_id, actor_kind, actor_pseudonym, action, object_type, "
    "object_id, outcome, reason, correlation_id, before_state, after_state) "
    "ON spa.audit_event TO spa_app, spa_worker",
    "GRANT SELECT (tenant_id, subject_oid, directory_tid, role, engagement_id, revoked_at) "
    "ON spa.membership TO spa_auth_owner",
]

AUDIT_GUARD = [
    # Logical append-only: no role holds UPDATE, DELETE or TRUNCATE, and these triggers
    # refuse them even for the owner. A superuser, or a migration that drops the
    # triggers, can still change rows; that is documented, not hidden.
    """CREATE FUNCTION spa.reject_audit_change() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            RAISE EXCEPTION 'audit_event is append-only';
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.reject_audit_change() FROM PUBLIC",
    "CREATE TRIGGER audit_event_append_only BEFORE UPDATE OR DELETE ON spa.audit_event "
    "FOR EACH ROW EXECUTE FUNCTION spa.reject_audit_change()",
    "CREATE TRIGGER audit_event_no_truncate BEFORE TRUNCATE ON spa.audit_event "
    "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_audit_change()",
]

BOOTSTRAP = [
    # No arguments: the subject comes only from the settings the unit of work sets from
    # the verified token. Revoked rows are filtered before anything is returned.
    # (Built from module constants only.)
    f"""CREATE FUNCTION auth.my_memberships()
        RETURNS TABLE (tenant_id uuid, role text, engagement_id uuid)
        LANGUAGE sql STABLE SECURITY DEFINER
        SET search_path = pg_catalog, pg_temp
        AS $$
            SELECT m.tenant_id, m.role, m.engagement_id
              FROM spa.membership AS m
             WHERE m.revoked_at IS NULL
               AND m.subject_oid = {_AUTH_OID}
               AND m.directory_tid = {_AUTH_TID}
             ORDER BY m.tenant_id, m.role
        $$""",  # noqa: S608
    "REVOKE ALL ON FUNCTION auth.my_memberships() FROM PUBLIC",
    "GRANT EXECUTE ON FUNCTION auth.my_memberships() TO spa_app, spa_worker",
    # Hand the function to its NOLOGIN owner. PostgreSQL 16 needs SET ROLE on the new
    # owner and CREATE for it on the schema; CREATE is withdrawn straight after.
    "GRANT CREATE ON SCHEMA auth TO spa_auth_owner",
    "ALTER FUNCTION auth.my_memberships() OWNER TO spa_auth_owner",
    "REVOKE CREATE ON SCHEMA auth FROM spa_auth_owner",
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Create the baseline schema."""
    rls: list[str] = []
    for table in TENANT_TABLES:
        rls += [*forced_rls(table), tenant_policy(table)]
    _execute([*TABLES, *rls, *POLICIES, *GRANTS, *AUDIT_GUARD, *BOOTSTRAP])


def downgrade() -> None:
    """Remove everything ``upgrade`` created; roles and schemas stay."""
    _execute(
        [
            # Only the owner can drop the function; the migrator enters it briefly.
            "GRANT USAGE ON SCHEMA auth TO spa_auth_owner",
            "SET ROLE spa_auth_owner",
            "DROP FUNCTION auth.my_memberships()",
            "RESET ROLE",
            "REVOKE USAGE ON SCHEMA auth FROM spa_auth_owner",
            "DROP TABLE spa.audit_event, spa.poison_obligation, spa.processed_event, "
            "spa.outbox, spa.membership, spa.membership_subject, spa.engagement, spa.tenant",
            "DROP FUNCTION spa.reject_audit_change()",
            "REVOKE USAGE ON SCHEMA spa FROM spa_app, spa_worker, spa_dispatcher, spa_auth_owner",
            "REVOKE USAGE ON SCHEMA auth FROM spa_app, spa_worker",
        ]
    )
