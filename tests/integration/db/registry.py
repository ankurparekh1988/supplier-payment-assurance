"""The expected security shape of every relation and function, written out by hand.

Every relation in the owned schemas must be listed here, and everything listed must
exist. A PR that adds a table adds its entry in the same PR, so the conformance checks
can never pass vacuously over an unregistered table. Policy expressions are compared
as PostgreSQL deparses them.
"""

from dataclasses import dataclass, field, replace
from typing import Literal

SCHEMAS = ["spa", "auth"]
TENANT_TABLE = "spa.tenant"
TENANT_ROLES = ("spa_app", "spa_migrator", "spa_worker")
TENANT_EXPR = "(tenant_id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid)"

Policy = tuple[str, str, tuple[str, ...], str, str | None, str | None]
ForeignKey = tuple[tuple[str, ...], str, tuple[str, ...], str]

TENANT_POLICY: Policy = (
    "tenant_isolation",
    "PERMISSIVE",
    TENANT_ROLES,
    "ALL",
    TENANT_EXPR,
    TENANT_EXPR,
)
TENANT_FK: ForeignKey = (("tenant_id",), TENANT_TABLE, ("id",), "a")


@dataclass(frozen=True)
class Table:
    """Expected shape of one relation.

    ``kind``: ``tenant`` (tenant_id, forced RLS), ``shared`` (configuration read through
    column grants), ``system`` (no runtime access at all), ``view`` (a
    ``security_invoker`` view: its readers' own row-level security applies underneath) or
    ``barrier`` (a ``security_barrier`` view that runs as its NOLOGIN owner, whose own
    policies apply underneath; only the agent's views, migration 0014).
    A classified table is either an approved ``root``, which sets its own class, or a
    ``dependent`` that must inherit its class from ``class_parent`` through a composite
    key. A barrier view projecting ``restricted_class`` reads it from ``class_source``.
    """

    kind: Literal["tenant", "shared", "system", "view", "barrier"]
    policies: frozenset[Policy] = frozenset()
    grants: frozenset[tuple[str, str]] = frozenset()
    column_grants: frozenset[tuple[str, str, str]] = frozenset()
    foreign_keys: frozenset[ForeignKey] = frozenset()
    classification: Literal["root", "dependent"] | None = None
    class_parent: str | None = None
    class_source: str | None = None
    owner: str = "spa_migrator"


@dataclass(frozen=True)
class Function:
    """Expected shape of one function."""

    owner: str
    security_definer: bool
    search_path: str = "pg_catalog, pg_temp"
    execute: tuple[str, ...] = field(default_factory=tuple)


def _columns(columns: str, grantees: tuple[str, ...], privilege: str) -> set[tuple[str, str, str]]:
    return {(c.strip(), g, privilege) for c in columns.split(",") for g in grantees}


_DISPATCHER_OUTBOX = (
    "id, tenant_id, event_type, dedup_key, status, lease_owner, lease_gen, lease_until, "
    "failure_count, publish_count, last_published_at, publish_attempted_at, replay_count, "
    "created_at"
)
_APP_OUTBOX_READ = (
    "id, tenant_id, event_type, dedup_key, status, lease_gen, lease_until, failure_count, "
    "replay_count, created_at, subject_id"
)
_APP_OUTBOX_UPDATE = (
    "status, failure_count, replay_count, replayed_by, replayed_by_tid, lease_owner, "
    "lease_until, publish_count, last_published_at, publish_attempted_at, terminal_at"
)
_WORKER_OUTBOX_UPDATE = (
    "status, outcome, lease_owner, lease_gen, lease_until, failure_count, terminal_at"
)
_OBLIGATION_INSERT = "outbox_id, replay_count, tenant_id"
_ENVELOPE_INSERT = (
    "id, tenant_id, event_type, dedup_key, subject_id, actor_kind, actor_oid, "
    "actor_directory_tid, actor_service"
)
_AUDIT_INSERT = (
    "tenant_id, actor_kind, actor_pseudonym, action, object_type, object_id, outcome, reason, "
    "correlation_id, before_state, after_state"
)
_AUTH_QUAL = (
    "((revoked_at IS NULL) AND "
    "(subject_oid = (NULLIF(current_setting('app.auth_oid'::text, true), ''::text))::uuid) AND "
    "(directory_tid = (NULLIF(current_setting('app.auth_tid'::text, true), ''::text))::uuid))"
)
_LOCK_QUAL = (
    "((revoked_at IS NULL) AND "
    "(subject_oid = (NULLIF(current_setting('app.auth_oid'::text, true), ''::text))::uuid) AND "
    "(directory_tid = (NULLIF(current_setting('app.auth_tid'::text, true), ''::text))::uuid) AND "
    "(tenant_id = (NULLIF(current_setting('app.tenant_id'::text, true), ''::text))::uuid))"
)
_RUNTIME = ("spa_app", "spa_worker")
_RUN_INSERT = "id, tenant_id, source, period, force_fetch, deadline_at"
_RUN_UPDATE = (
    "finished_at, outcome, reason, manifest_id, observed_url, observed_status, observed_etag, "
    "observed_last_modified, observed_sha256, observation_seq"
)
_MANIFEST_INSERT = (
    "id, tenant_id, source, period, version, origin_run_id, resource_name, resource_url, "
    "effective_url, fetched_at, etag, last_modified, sha256, byte_size, encoding, "
    "header_fingerprint, raw_header_fingerprint, adapter_version, licence, "
    "licence_evidence_url, attribution, publisher_statement, rows_read, rows_staged, "
    "raw_delete_by"
)
_MANIFEST_UPDATE = (
    "status, verified_at, rows_normalized, rows_rejected, raw_disposition, raw_deleted_at, "
    "raw_deleted_rows, normalizer_version"
)
_PAYMENT_INSERT = (
    "id, tenant_id, manifest_id, source, period, record_number, line_number, supplier_status, "
    "supplier_name, amount, amount_basis, payment_date, expense_type, reference, "
    "irrecoverable_vat, card_payment, service_area, purpose"
)
_REJECTION_INSERT = (
    "tenant_id, manifest_id, record_number, line_number, code, field, source_fingerprint"
)
_SUPPLIER_INSERT = "tenant_id, id, origin_rule_version, origin_key"
_KEY_INSERT = "tenant_id, rule_version, name_key, exclusion"
_ALIAS_INSERT = (
    "tenant_id, rule_version, exact_name, name_key, method, mode, exclusion, "
    "first_manifest_id, first_record_number"
)
_DUP_RUN_INSERT = (
    "tenant_id, id, source, period, manifest_id, rule_version, rule_fingerprint, "
    "reference_semantics, a_back, a_fwd, back_days, fwd_days, caps_fingerprint, "
    "snapshot_digest, evidence_digest, slots, gap_slots, flags, rule1_flags, rule2_flags, "
    "rule3_flags, rule4_flags, suppressed, reversal_rows, matched, contested, ambiguous, "
    "incomplete_rows, eligible, below_floor_pairs, below_floor_amount, swap_not_checked, "
    "unaligned, gap_payments, reversal_none, reversal_incomplete_unseen"
)
_DUP_SLOT_INSERT = (
    "tenant_id, run_id, source, period, state, manifest_id, rule_version, rule_fingerprint"
)
_DUP_REVERSAL_INSERT = (
    "tenant_id, run_id, payment_id, status, strong_count, possible_count, credit_payment_id"
)
_DUP_FLAG_INSERT = (
    "tenant_id, run_id, pair_key, rule, earlier_payment_id, later_payment_id, "
    "earlier_manifest_id, later_manifest_id, earlier_supplier_id, later_supplier_id, "
    "amount, day_gap, reference_relation, expense_relation, reversal_status, "
    "credit_payment_id, gap_boundary, unaligned, severity, disposition, restricted_class"
)
_DUP_SEAL_INSERT = "tenant_id, run_id, evidence_digest, flags, reversal_rows"
_RESOLUTION_INSERT = (
    "tenant_id, manifest_id, rule_version, rule_fingerprint, named_payments, "
    "absent_payments, distinct_spellings, resolved_spellings, excluded_spellings, "
    "exact_only_spellings, resolved_payments, excluded_payments"
)
_COMPANY_CHECK_INSERT = (
    "tenant_id, id, supplier_id, kind, outcome, rule_version, query, company_number, "
    "company_name, raw_status, previous_names, incorporated_on, dissolved_on, postcode, "
    "candidates, incomplete, response_sha256, restricted_class"
)
_SUPPLIER_COMPANY_INSERT = (
    "tenant_id, supplier_id, version, action, method, company_number, profile_check_id, "
    "rule_version, restricted_class"
)
# The app's path from a member payment's spelling to its supplier (SPA-15), and no more.
_APP_SUPPLIER_READ = "tenant_id, id, origin_rule_version, origin_key"
# Spelled out here, not imported, so the registry checks the migration independently.
_RULE_INSERTS = {
    "rulebook": (
        "key, publisher, title, applies_source, corpus_class, licence, licence_url, attribution"
    ),
    "rule_version": "rulebook_key, version, version_label, effective_from, file_sha256, source",
    "rule_clause": "rulebook_key, version, clause_id, ordinal, heading, body, text_sha256, page",
    "rule_clause_embedding": "rulebook_key, version, clause_id, model, embedding",
    "rule_query_embedding": "text_sha256, model, query, embedding",
}
RULE_OWNER_READS = {
    "rulebook": (
        "key, publisher, title, applies_source, corpus_class, licence, licence_url, attribution"
    ),
    "rule_version": "rulebook_key, version, version_label, effective_from",
    "rule_clause": "rulebook_key, version, clause_id, ordinal, heading, body, text_sha256, tsv",
    "rule_clause_embedding": "rulebook_key, version, clause_id, model, embedding",
    "rule_query_embedding": "text_sha256, model, embedding",
}
_SANCTION_LIST_INSERT = (
    "id, file_sha256, generated_on, validation, schema_path, schema_sha256, entries, names"
)
_SANCTION_ENTRY_INSERT = (
    "list_id, unique_id, kind, regime, designated_on, names, registration_numbers, postcodes, "
    "birth_months, nationalities"
)
_SANCTION_LOAD_INSERT = (
    "sequence, file_sha256, outcome, reason, list_id, validation, schema_path, schema_sha256, "
    "generated_on"
)
_SCREENING_RUN_INSERT = (
    "tenant_id, id, load_sequence, list_id, rule_version, scope, suppliers, strong, possible, "
    "not_screened, no_match, started_at, restricted_class"
)
_SCREENING_RESULT_INSERT = (
    "tenant_id, run_id, supplier_id, result, direct_state, direct_reason, identity_state, "
    "identity_reason, related_state, related_reason, hits, company_number, restricted_class"
)
_SCREENING_CASE_INSERT = (
    "tenant_id, id, case_key, supplier_id, subject_kind, subject_key, unique_id, status, "
    "version, head_hit_id, restricted_class"
)
_SCREENING_HIT_INSERT = (
    "tenant_id, id, case_id, run_id, supplier_id, subject_kind, subject_key, subject_form, "
    "list_id, unique_id, matched_form, score, corroboration, agreed, result, relationship, "
    "control_band, source_date, evidence_digest, restricted_class"
)
_SCREENING_DECISION_INSERT = (
    "tenant_id, id, case_id, case_version, hit_id, decision, comment, actor_pseudonym, "
    "actor_role, idempotency_key, request_digest, restricted_class"
)
_SCREENING_READ = frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")})
_APP_ALIAS_READ = "tenant_id, rule_version, exact_name, name_key"
ENGAGEMENT_PAYMENT: Policy = (
    "engagement_scope",
    "RESTRICTIVE",
    ("public",),
    "ALL",
    "((current_setting('app.auth_mode'::text, true) = ANY (ARRAY['member'::text, 'ser"
    "vice'::text])) OR ((current_setting('app.auth_mode'::text, true) = 'auditor'::te"
    "xt) AND (NULLIF(current_setting('app.engagement_id'::text, true), ''::text) IS N"
    "OT NULL) AND ((payment_date >= (NULLIF(current_setting('app.eng_from'::text, tru"
    "e), ''::text))::date) AND (payment_date <= (NULLIF(current_setting('app.eng_to':"
    ":text, true), ''::text))::date)) AND ('payment'::text = ANY (string_to_array(NUL"
    "LIF(current_setting('app.eng_classes'::text, true), ''::text), ','::text)))))",
    None,
)
_MANIFEST_FK: ForeignKey = (
    ("tenant_id", "manifest_id"),
    "spa.source_manifest",
    ("tenant_id", "id"),
    "a",
)
_SESSION_KEY = "tenant_id, directory_tid, subject_oid, sid"
SCREENING_POLICY: Policy = (
    "screening_restricted",
    "RESTRICTIVE",
    ("public",),
    "ALL",
    "((restricted_class = 'STANDARD'::text) OR ((restricted_class = 'SCREENING'::text) AND "
    "(current_setting('app.perm_screening'::text, true) = 'on'::text)))",
    "((restricted_class = 'STANDARD'::text) OR ((restricted_class = 'SCREENING'::text) AND "
    "(current_setting('app.perm_screening'::text, true) = 'on'::text)))",
)
_DUP_RUN_FK: ForeignKey = (("tenant_id", "run_id"), "spa.duplicate_run", ("tenant_id", "id"), "a")
_DUP_SLOT_MANIFEST_FK: ForeignKey = (
    ("tenant_id", "manifest_id", "source", "period"),
    "spa.source_manifest",
    ("tenant_id", "id", "source", "period"),
    "a",
)


def _payment_fk(column: str) -> ForeignKey:
    return (("tenant_id", column), "spa.payment", ("tenant_id", "id"), "a")


def _supplier_fk(column: str) -> ForeignKey:
    return (("tenant_id", column), "spa.supplier", ("tenant_id", "id"), "a")


def _read(name: str = "dispatcher_read") -> Policy:
    return (name, "PERMISSIVE", ("spa_dispatcher",), "SELECT", "true", None)


def _update(name: str) -> Policy:
    return (name, "PERMISSIVE", ("spa_dispatcher",), "UPDATE", "true", "true")


TABLES: dict[str, Table] = {
    "spa.alembic_version": Table("system"),
    "spa.tenant": Table(
        "shared",
        column_grants=frozenset(
            _columns("id, status", (*_RUNTIME, "spa_dispatcher"), "SELECT")
            # The organisation's display name, for /me (migration 0011).
            | _columns("display_name", ("spa_app",), "SELECT")
        ),
    ),
    "spa.engagement": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({(g, "SELECT") for g in _RUNTIME}),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    "spa.membership_subject": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({(g, "SELECT") for g in _RUNTIME}),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    "spa.membership": Table(
        "tenant",
        policies=frozenset(
            {
                TENANT_POLICY,
                ("auth_bootstrap", "PERMISSIVE", ("spa_auth_owner",), "SELECT", _AUTH_QUAL, None),
                # The lock function's FOR SHARE needs an UPDATE policy; it allows no update.
                ("auth_lock", "PERMISSIVE", ("spa_auth_owner",), "UPDATE", _LOCK_QUAL, "false"),
            }
        ),
        grants=frozenset({(g, "SELECT") for g in _RUNTIME}),
        column_grants=frozenset(
            _columns(
                "tenant_id, subject_oid, directory_tid, role, engagement_id, revoked_at",
                ("spa_auth_owner",),
                "SELECT",
            )
            | _columns("revoked_at", ("spa_auth_owner",), "UPDATE")
        ),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "subject_oid", "kind"),
                    "spa.membership_subject",
                    ("tenant_id", "subject_oid", "kind"),
                    "a",
                ),
                (("tenant_id", "engagement_id"), "spa.engagement", ("tenant_id", "id"), "a"),
            }
        ),
    ),
    "spa.outbox": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, _read(), _update("dispatcher_publish")}),
        grants=frozenset({("spa_worker", "SELECT"), ("spa_worker", "DELETE")}),
        column_grants=frozenset(
            _columns(_ENVELOPE_INSERT, _RUNTIME, "INSERT")
            | _columns(_DISPATCHER_OUTBOX, ("spa_dispatcher",), "SELECT")
            | _columns(
                "status, last_published_at, publish_count, publish_attempted_at",
                ("spa_dispatcher",),
                "UPDATE",
            )
            | _columns(_WORKER_OUTBOX_UPDATE, ("spa_worker",), "UPDATE")
            | _columns(_APP_OUTBOX_READ, ("spa_app",), "SELECT")
            | _columns(_APP_OUTBOX_UPDATE, ("spa_app",), "UPDATE")
        ),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    "spa.processed_event": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, _read()}),
        grants=frozenset({("spa_worker", "SELECT"), ("spa_worker", "DELETE")}),
        column_grants=frozenset(
            _columns("tenant_id, dedup_key, outbox_id", ("spa_worker",), "INSERT")
            # The tenant beside the key: the sweep's dedup check never crosses tenants.
            | _columns("tenant_id, dedup_key", ("spa_dispatcher",), "SELECT")
            | _columns("tenant_id, outbox_id", ("spa_app",), "SELECT")
        ),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "outbox_id", "dedup_key"),
                    "spa.outbox",
                    ("tenant_id", "id", "dedup_key"),
                    "a",
                ),
            }
        ),
    ),
    "spa.poison_obligation": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, _read(), _update("dispatcher_mark")}),
        grants=frozenset({("spa_worker", "SELECT"), ("spa_worker", "DELETE")}),
        column_grants=frozenset(
            _columns(
                "outbox_id, replay_count, tenant_id, created_at, published_at, attempted_at",
                ("spa_dispatcher",),
                "SELECT",
            )
            | _columns("published_at, attempted_at", ("spa_dispatcher",), "UPDATE")
            | _columns(_OBLIGATION_INSERT, ("spa_worker", "spa_app"), "INSERT")
        ),
        foreign_keys=frozenset(
            {TENANT_FK, (("tenant_id", "outbox_id"), "spa.outbox", ("tenant_id", "id"), "a")}
        ),
    ),
    # Sessions are never deleted: an expired row keeps the latest sign-in as a high-water.
    "spa.user_session": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_app", "SELECT")}),
        column_grants=frozenset(
            _columns(f"{_SESSION_KEY}, fresh_auth_at", ("spa_app",), "INSERT")
            | _columns("last_seen_at, fresh_auth_at", ("spa_app",), "UPDATE")
        ),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    "spa.step_up_challenge": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_app", "SELECT")}),
        column_grants=frozenset(
            _columns(f"{_SESSION_KEY}, nonce_hash, issued_at, expires_at", ("spa_app",), "INSERT")
            | _columns("nonce_hash, issued_at, expires_at, consumed_at", ("spa_app",), "UPDATE")
        ),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    "spa.audit_event": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({(g, "SELECT") for g in _RUNTIME}),
        column_grants=frozenset(_columns(_AUDIT_INSERT, _RUNTIME, "INSERT")),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    # Ingestion (SPA-06): the worker alone. No API, auditor, dispatcher or scanner access.
    "spa.import_run": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_RUN_INSERT, ("spa_worker",), "INSERT")
            | _columns(_RUN_UPDATE, ("spa_worker",), "UPDATE")
        ),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "manifest_id", "source", "period"),
                    "spa.source_manifest",
                    ("tenant_id", "id", "source", "period"),
                    "a",
                ),
            }
        ),
    ),
    "spa.source_manifest": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_MANIFEST_INSERT, ("spa_worker",), "INSERT")
            | _columns(_MANIFEST_UPDATE, ("spa_worker",), "UPDATE")
        ),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "origin_run_id", "source", "period"),
                    "spa.import_run",
                    ("tenant_id", "id", "source", "period"),
                    "a",
                ),
            }
        ),
    ),
    "spa.raw_row": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", p) for p in ("SELECT", "INSERT", "DELETE")}),
        foreign_keys=frozenset({TENANT_FK, _MANIFEST_FK}),
    ),
    # Normalization (SPA-07). Payments are the auditor-scoped record class: the app reads
    # the base table under the engagement policy; everything else is the worker's.
    "spa.payment": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, ENGAGEMENT_PAYMENT}),
        grants=frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")}),
        column_grants=frozenset(_columns(_PAYMENT_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "manifest_id", "source", "period"),
                    "spa.source_manifest",
                    ("tenant_id", "id", "source", "period"),
                    "a",
                ),
            }
        ),
    ),
    "spa.payment_rejection": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_REJECTION_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset({TENANT_FK, _MANIFEST_FK}),
    ),
    "spa.normalized_version": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT"), ("spa_worker", "INSERT")}),
        foreign_keys=frozenset({TENANT_FK, _MANIFEST_FK}),
    ),
    # Worker-only for now; an application reader needs its own reviewed boundary (R31).
    "spa.month_current_version": Table("view", grants=frozenset({("spa_worker", "SELECT")})),
    "spa.current_payment": Table("view", grants=frozenset({("spa_worker", "SELECT")})),
    "spa.payment_500": Table("view", grants=frozenset({("spa_worker", "SELECT")})),
    # Supplier resolution (SPA-08): worker-only, immutable; no application reader yet.
    "spa.supplier": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_SUPPLIER_INSERT, ("spa_worker",), "INSERT")
            | _columns(_APP_SUPPLIER_READ, ("spa_app",), "SELECT")
        ),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "origin_rule_version", "origin_key"),
                    "spa.supplier_key",
                    ("tenant_id", "rule_version", "name_key"),
                    "a",
                ),
            }
        ),
    ),
    "spa.supplier_key": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_KEY_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    "spa.supplier_alias": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_ALIAS_INSERT, ("spa_worker",), "INSERT")
            | _columns(_APP_ALIAS_READ, ("spa_app",), "SELECT")
        ),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "rule_version", "name_key"),
                    "spa.supplier_key",
                    ("tenant_id", "rule_version", "name_key"),
                    "a",
                ),
                (
                    ("tenant_id", "first_manifest_id", "first_record_number"),
                    "spa.payment",
                    ("tenant_id", "manifest_id", "record_number"),
                    "a",
                ),
            }
        ),
    ),
    # No foreign key to source_manifest: its guard reads the version without a lock.
    "spa.supplier_resolution": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_RESOLUTION_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset({TENANT_FK}),
    ),
    "spa.payment_supplier": Table("view", grants=frozenset({("spa_worker", "SELECT")})),
    "spa.month_supplier_coverage": Table("view", grants=frozenset({("spa_worker", "SELECT")})),
    # Supplier identity (SPA-15): worker-written, immutable company evidence; the app reads
    # it for the case-detail member company status.
    "spa.company_check": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")}),
        column_grants=frozenset(_columns(_COMPANY_CHECK_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset({TENANT_FK, _supplier_fk("supplier_id")}),
        classification="root",
    ),
    "spa.supplier_company": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")}),
        column_grants=frozenset(_columns(_SUPPLIER_COMPANY_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                _supplier_fk("supplier_id"),
                (
                    ("tenant_id", "supplier_id", "previous_version"),
                    "spa.supplier_company",
                    ("tenant_id", "supplier_id", "version"),
                    "a",
                ),
                (
                    ("tenant_id", "profile_check_id", "supplier_id", "company_number"),
                    "spa.company_check",
                    ("tenant_id", "id", "supplier_id", "company_number"),
                    "a",
                ),
            }
        ),
        classification="root",
    ),
    # The UK Sanctions List (SPA-17): shared reference data, no tenant; worker-written,
    # immutable, read by the app and the worker.
    "spa.sanction_list": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")}),
        column_grants=frozenset(_columns(_SANCTION_LIST_INSERT, ("spa_worker",), "INSERT")),
    ),
    "spa.sanction_entry": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")}),
        column_grants=frozenset(_columns(_SANCTION_ENTRY_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset({(("list_id",), "spa.sanction_list", ("id",), "a")}),
    ),
    "spa.sanction_load": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")}),
        column_grants=frozenset(_columns(_SANCTION_LOAD_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                (("previous_sequence",), "spa.sanction_load", ("sequence",), "a"),
                (("list_id", "file_sha256"), "spa.sanction_list", ("id", "file_sha256"), "a"),
            }
        ),
    ),
    # Procedure rules (SPA-21): shared reference data, no tenant; worker-written and
    # immutable, read only by the worker and, through the agent's rule views, their owner.
    "spa.rulebook": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_RULE_INSERTS["rulebook"], ("spa_worker",), "INSERT")
            | _columns(RULE_OWNER_READS["rulebook"], ("spa_view_owner",), "SELECT")
        ),
    ),
    "spa.rule_version": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_RULE_INSERTS["rule_version"], ("spa_worker",), "INSERT")
            | _columns(RULE_OWNER_READS["rule_version"], ("spa_view_owner",), "SELECT")
        ),
        foreign_keys=frozenset({(("rulebook_key",), "spa.rulebook", ("key",), "a")}),
    ),
    "spa.rule_clause": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_RULE_INSERTS["rule_clause"], ("spa_worker",), "INSERT")
            | _columns(RULE_OWNER_READS["rule_clause"], ("spa_view_owner",), "SELECT")
        ),
        foreign_keys=frozenset(
            {(("rulebook_key", "version"), "spa.rule_version", ("rulebook_key", "version"), "a")}
        ),
    ),
    "spa.rule_clause_embedding": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_RULE_INSERTS["rule_clause_embedding"], ("spa_worker",), "INSERT")
            | _columns(RULE_OWNER_READS["rule_clause_embedding"], ("spa_view_owner",), "SELECT")
        ),
        foreign_keys=frozenset(
            {
                (
                    ("rulebook_key", "version", "clause_id"),
                    "spa.rule_clause",
                    ("rulebook_key", "version", "clause_id"),
                    "a",
                )
            }
        ),
    ),
    "spa.rule_query_embedding": Table(
        "shared",
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(
            _columns(_RULE_INSERTS["rule_query_embedding"], ("spa_worker",), "INSERT")
            | _columns(RULE_OWNER_READS["rule_query_embedding"], ("spa_view_owner",), "SELECT")
        ),
    ),
    # Screening (SPA-18 to SPA-20): the tenant's restricted results, worker-written and
    # read by the app's review routes; the app records decisions and sets case status.
    # Each is a root fixed to SCREENING.
    "spa.screening_run": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=_SCREENING_READ,
        column_grants=frozenset(_columns(_SCREENING_RUN_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (("load_sequence",), "spa.sanction_load", ("sequence",), "a"),
                (("list_id",), "spa.sanction_list", ("id",), "a"),
                (("load_sequence", "list_id"), "spa.sanction_load", ("sequence", "list_id"), "a"),
            }
        ),
        classification="root",
    ),
    "spa.screening_result": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=_SCREENING_READ,
        column_grants=frozenset(_columns(_SCREENING_RESULT_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                _supplier_fk("supplier_id"),
                (("tenant_id", "run_id"), "spa.screening_run", ("tenant_id", "id"), "a"),
            }
        ),
        classification="root",
    ),
    "spa.screening_case": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=_SCREENING_READ,
        column_grants=frozenset(
            _columns(_SCREENING_CASE_INSERT, ("spa_worker",), "INSERT")
            | _columns("status, version, head_hit_id", ("spa_worker",), "UPDATE")
            | _columns("status", ("spa_app",), "UPDATE")
        ),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                _supplier_fk("supplier_id"),
                (
                    ("tenant_id", "head_hit_id", "id"),
                    "spa.screening_hit",
                    ("tenant_id", "id", "case_id"),
                    "a",
                ),
            }
        ),
        classification="root",
    ),
    "spa.screening_hit": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=_SCREENING_READ,
        column_grants=frozenset(_columns(_SCREENING_HIT_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    (
                        "tenant_id",
                        "case_id",
                        "supplier_id",
                        "subject_kind",
                        "subject_key",
                        "unique_id",
                    ),
                    "spa.screening_case",
                    ("tenant_id", "id", "supplier_id", "subject_kind", "subject_key", "unique_id"),
                    "a",
                ),
                (("tenant_id", "run_id"), "spa.screening_run", ("tenant_id", "id"), "a"),
                (("list_id", "unique_id"), "spa.sanction_entry", ("list_id", "unique_id"), "a"),
            }
        ),
        classification="root",
    ),
    "spa.screening_decision": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=frozenset({("spa_app", "SELECT")}),
        column_grants=frozenset(_columns(_SCREENING_DECISION_INSERT, ("spa_app",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "hit_id", "case_id"),
                    "spa.screening_hit",
                    ("tenant_id", "id", "case_id"),
                    "a",
                ),
            }
        ),
        classification="root",
    ),
    # Duplicate detection (SPA-09): worker-only, immutable, published by a seal.
    "spa.duplicate_run": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_DUP_RUN_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                (
                    ("tenant_id", "manifest_id", "source", "period"),
                    "spa.source_manifest",
                    ("tenant_id", "id", "source", "period"),
                    "a",
                ),
            }
        ),
    ),
    "spa.duplicate_run_slot": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_DUP_SLOT_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset({TENANT_FK, _DUP_RUN_FK, _DUP_SLOT_MANIFEST_FK}),
    ),
    "spa.duplicate_reversal": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_DUP_REVERSAL_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                _DUP_RUN_FK,
                _payment_fk("payment_id"),
                _payment_fk("credit_payment_id"),
            }
        ),
    ),
    # An independent fixed-class STANDARD evidence root (owner-approved, R54-Q6).
    "spa.duplicate_flag": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY, SCREENING_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_DUP_FLAG_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset(
            {
                TENANT_FK,
                _DUP_RUN_FK,
                _payment_fk("earlier_payment_id"),
                _payment_fk("later_payment_id"),
                _supplier_fk("earlier_supplier_id"),
                _supplier_fk("later_supplier_id"),
                (
                    (
                        "tenant_id",
                        "run_id",
                        "later_payment_id",
                        "reversal_status",
                        "credit_payment_id",
                    ),
                    "spa.duplicate_reversal",
                    ("tenant_id", "run_id", "payment_id", "status", "credit_payment_id"),
                    "a",
                ),
            }
        ),
        classification="root",
    ),
    "spa.duplicate_run_seal": Table(
        "tenant",
        policies=frozenset({TENANT_POLICY}),
        grants=frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(_columns(_DUP_SEAL_INSERT, ("spa_worker",), "INSERT")),
        foreign_keys=frozenset({TENANT_FK, _DUP_RUN_FK}),
    ),
    "spa.duplicate_current_run": Table("view", grants=frozenset({("spa_worker", "SELECT")})),
    "spa.duplicate_current_flag": Table("view", grants=frozenset({("spa_worker", "SELECT")})),
}


# --- Duplicate review cases (SPA-10) ---
MEMBER_ONLY_EXPR = (
    "(current_setting('app.auth_mode'::text, true) = ANY (ARRAY['member'::text, 'service'::text]))"
)
CASE_MEMBER_ONLY: Policy = (
    "case_member_only", "RESTRICTIVE", ("public",), "ALL", MEMBER_ONLY_EXPR, MEMBER_ONLY_EXPR,
)  # fmt: skip
CURRENCY_POLICY: Policy = (
    "case_currency_read", "PERMISSIVE", ("spa_case_currency",), "SELECT", TENANT_EXPR, None,
)  # fmt: skip
CURRENCY_READS = {
    "spa.import_run": "tenant_id, source, period, manifest_id, observation_seq",
    "spa.source_manifest": "tenant_id, id, status, raw_disposition",
    "spa.supplier_resolution": "tenant_id, manifest_id, rule_version, rule_fingerprint",
    "spa.duplicate_run": "tenant_id, id, source, period, manifest_id",
    "spa.duplicate_run_slot": (
        "tenant_id, run_id, source, period, state, manifest_id, rule_fingerprint"
    ),
    "spa.duplicate_run_seal": "tenant_id, run_id",
    "spa.case_build": "tenant_id, id, generation",
    "spa.case_build_target": (
        "tenant_id, build_id, source, period, version_state, manifest_id, "
        "resolution_fingerprint, run_id"
    ),
    "spa.case_build_seal": "tenant_id, build_id",
}
"""The currency role's only reads (owner approval 2026-12-06), through its function."""
for _name in ("spa.month_current_version", "spa.month_supplier_coverage"):
    TABLES[_name] = replace(
        TABLES[_name], grants=TABLES[_name].grants | {("spa_case_currency", "SELECT")}
    )
for _name, _cols in CURRENCY_READS.items():
    if _name in TABLES:
        TABLES[_name] = replace(
            TABLES[_name],
            policies=TABLES[_name].policies | {CURRENCY_POLICY},
            column_grants=TABLES[_name].column_grants
            | _columns(_cols, ("spa_case_currency",), "SELECT"),
        )

_CASE_POLICIES = frozenset({TENANT_POLICY, CASE_MEMBER_ONLY})
_CLASSIFIED_POLICIES = _CASE_POLICIES | {SCREENING_POLICY}
_BUILD_FK: ForeignKey = (("tenant_id", "build_id"), "spa.case_build", ("tenant_id", "id"), "a")
_REVISION_FK: ForeignKey = (
    ("tenant_id", "case_id", "revision_no", "family", "restricted_class"),
    "spa.case_revision",
    ("tenant_id", "case_id", "revision_no", "family", "restricted_class"),
    "a",
)


def _case_fk(column: str) -> ForeignKey:
    return (
        ("tenant_id", column, "family", "restricted_class"),
        "spa.review_case",
        ("tenant_id", "id", "family", "restricted_class"),
        "a",
    )


_W_BUILD = (
    "tenant_id, id, generation, publish_seconds, target_digest, case_state_digest, "
    "plan_digest, targets, batches, projections, new_cases, revisions, links, supersessions"
)
_W_TARGET = (
    "tenant_id, build_id, source, period, version_state, manifest_id, "
    "resolution_fingerprint, run_id"
)
_W_PLAN = "tenant_id, build_id, batch_no, kind, items, rows, items_digest"
_W_CASE = (
    "tenant_id, id, case_key, case_type, family, status, version, revision_no, "
    "origin_case_id, created_build_id, restricted_class"
)
_W_REVISION = (
    "tenant_id, case_id, revision_no, family, build_id, anchor_payment_id, grouping_key, "
    "amount, n, m, candidate_flags, suppressed_flags, severity, reasons, exposure, digest, "
    "restricted_class"
)
_W_REVISION_SEAL = "tenant_id, case_id, revision_no, flags, lines"
_W_FLAG = (
    "tenant_id, case_id, revision_no, family, run_id, pair_key, rule, earlier_payment_id, "
    "later_payment_id, disposition, reversal_status, credit_payment_id, severity, "
    "restricted_class"
)
_W_LINE = (
    "tenant_id, case_id, revision_no, family, payment_id, role, gross, target_run_id, "
    "reversal_source, reversal_row_run_id, reversal_status, credit_payment_id, "
    "contribution, restricted_class"
)
_W_PROJECTION = (
    "tenant_id, build_id, batch_no, case_id, revision_no, family, digest, restricted_class"
)
_W_LINK = "tenant_id, case_id, related_case_id, family, build_id, batch_no, restricted_class"
_W_SUPERSEDE = "tenant_id, build_id, batch_no, case_id, superseded_by"
_W_RECEIPT = "tenant_id, build_id, batch_no, items_digest"
_W_SEAL = "tenant_id, build_id, aggregate, components, incomplete_components, gap_targets"
_A_DECISION = (
    "tenant_id, id, case_id, case_version, revision_no, build_id, decision, actor_directory, "
    "actor_oid, actor_pseudonym, actor_role, label_source, label_kind, rule_fingerprint, "
    "idempotency_key, request_digest, restricted_class"
)
_BOTH_READ = frozenset({("spa_worker", "SELECT"), ("spa_app", "SELECT")})


def _case_table(
    worker_insert: str,
    fks: set[ForeignKey],
    classified: bool = False,
    parent: str | None = None,
    app_read: bool = True,
    extra_columns: set[tuple[str, str, str]] | None = None,
) -> Table:
    columns = _columns(worker_insert, ("spa_worker",), "INSERT") | (extra_columns or set())
    return Table(
        "tenant",
        policies=_CLASSIFIED_POLICIES if classified else _CASE_POLICIES,
        grants=_BOTH_READ if app_read else frozenset({("spa_worker", "SELECT")}),
        column_grants=frozenset(columns),
        foreign_keys=frozenset({TENANT_FK, *fks}),
        classification=("root" if parent is None else "dependent") if classified else None,
        class_parent=parent,
    )


TABLES.update(
    {
        "spa.case_build": _case_table(_W_BUILD, set()),
        "spa.case_build_target": _case_table(
            _W_TARGET,
            {_BUILD_FK, (("tenant_id", "run_id"), "spa.duplicate_run", ("tenant_id", "id"), "a")},
        ),
        "spa.case_build_batch_plan": _case_table(_W_PLAN, {_BUILD_FK}, app_read=False),
        "spa.review_case": _case_table(
            _W_CASE,
            {
                (("tenant_id", "created_build_id"), "spa.case_build", ("tenant_id", "id"), "a"),
                _case_fk("superseded_by"),
                _case_fk("origin_case_id"),
                (
                    ("tenant_id", "id", "revision_no"),
                    "spa.case_revision",
                    ("tenant_id", "case_id", "revision_no"),
                    "a",
                ),
                (
                    ("tenant_id", "last_decision_id"),
                    "spa.review_decision",
                    ("tenant_id", "id"),
                    "a",
                ),
            },
            classified=True,
            extra_columns=_columns(
                "status, version, revision_no, superseded_by, updated_at", ("spa_worker",), "UPDATE"
            )
            | _columns("status, version, last_decision_id, updated_at", ("spa_app",), "UPDATE"),
        ),
        "spa.case_revision": _case_table(
            _W_REVISION,
            {
                _case_fk("case_id"),
                _BUILD_FK,
                _payment_fk("anchor_payment_id"),
            },
            classified=True,
            parent="spa.review_case",
        ),
        "spa.case_revision_seal": _case_table(
            _W_REVISION_SEAL,
            {
                (
                    ("tenant_id", "case_id", "revision_no"),
                    "spa.case_revision",
                    ("tenant_id", "case_id", "revision_no"),
                    "a",
                )
            },
            app_read=False,
        ),
        "spa.case_flag": _case_table(
            _W_FLAG,
            {
                _REVISION_FK,
                (
                    ("tenant_id", "run_id", "pair_key", "restricted_class"),
                    "spa.duplicate_flag",
                    ("tenant_id", "run_id", "pair_key", "restricted_class"),
                    "a",
                ),
            },
            classified=True,
            parent="spa.case_revision",
        ),
        "spa.case_payment": _case_table(
            _W_LINE,
            {
                _REVISION_FK,
                _payment_fk("payment_id"),
                (("tenant_id", "target_run_id"), "spa.duplicate_run", ("tenant_id", "id"), "a"),
                (
                    ("tenant_id", "reversal_row_run_id", "payment_id"),
                    "spa.duplicate_reversal",
                    ("tenant_id", "run_id", "payment_id"),
                    "a",
                ),
                (
                    (
                        "tenant_id",
                        "reversal_row_run_id",
                        "payment_id",
                        "reversal_status",
                        "credit_payment_id",
                    ),
                    "spa.duplicate_reversal",
                    ("tenant_id", "run_id", "payment_id", "status", "credit_payment_id"),
                    "a",
                ),
            },
            classified=True,
            parent="spa.case_revision",
        ),
        "spa.case_build_case": _case_table(
            _W_PROJECTION, {_BUILD_FK, _REVISION_FK}, classified=True, parent="spa.case_revision"
        ),
        "spa.case_link": _case_table(
            _W_LINK,
            {_case_fk("case_id"), _case_fk("related_case_id"), _BUILD_FK},
            classified=True,
            parent="spa.review_case",
        ),
        "spa.case_build_supersede": _case_table(
            _W_SUPERSEDE,
            {
                _BUILD_FK,
                (("tenant_id", "case_id"), "spa.review_case", ("tenant_id", "id"), "a"),
                (("tenant_id", "superseded_by"), "spa.review_case", ("tenant_id", "id"), "a"),
            },
            app_read=False,
        ),
        "spa.case_build_batch": _case_table(
            _W_RECEIPT,
            {
                (
                    ("tenant_id", "build_id", "batch_no"),
                    "spa.case_build_batch_plan",
                    ("tenant_id", "build_id", "batch_no"),
                    "a",
                )
            },
            app_read=False,
        ),
        "spa.case_build_seal": _case_table(_W_SEAL, {_BUILD_FK}),
        "spa.review_decision": Table(
            "tenant",
            policies=_CLASSIFIED_POLICIES,
            grants=_BOTH_READ,
            column_grants=frozenset(_columns(_A_DECISION, ("spa_app",), "INSERT")),
            foreign_keys=frozenset(
                {
                    TENANT_FK,
                    (
                        ("tenant_id", "build_id", "case_id", "revision_no", "restricted_class"),
                        "spa.case_build_case",
                        ("tenant_id", "build_id", "case_id", "revision_no", "restricted_class"),
                        "a",
                    ),
                }
            ),
            classification="dependent",
            class_parent="spa.case_build_case",
        ),
        "spa.case_evidence_payment": Table("view", grants=frozenset({("spa_app", "SELECT")})),
    }
)
for _name in ("spa.case_build", "spa.case_build_target", "spa.case_build_seal"):
    TABLES[_name] = replace(
        TABLES[_name],
        policies=TABLES[_name].policies | {CURRENCY_POLICY},
        column_grants=TABLES[_name].column_grants
        | _columns(CURRENCY_READS[_name], ("spa_case_currency",), "SELECT"),
    )


FUNCTIONS: dict[str, Function] = {
    "auth.my_memberships()": Function(
        owner="spa_auth_owner", security_definer=True, execute=_RUNTIME
    ),
    # The worker reauthorizes a task's human actor under the same lock (R23 Q4).
    "auth.lock_my_membership()": Function(
        owner="spa_auth_owner", security_definer=True, execute=("spa_app", "spa_worker")
    ),
    # Trigger function: runs only from its triggers; nobody needs EXECUTE.
    "spa.reject_audit_change()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_import_run()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_source_manifest()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_raw_row()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_outcome()": Function(owner="spa_migrator", security_definer=False),
    "spa.require_verified()": Function(owner="spa_migrator", security_definer=False),
    "spa.reject_outcome_change()": Function(owner="spa_migrator", security_definer=False),
    "spa.embedding_norm(real[])": Function(
        owner="spa_migrator", security_definer=False, execute=("spa_worker",)
    ),
    "spa.guard_supplier_alias()": Function(owner="spa_migrator", security_definer=False),
    "spa.require_key_alias()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_supplier()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_supplier_resolution()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_supplier_company()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_screening_case()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_duplicate_unsealed()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_duplicate_slot()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_duplicate_flag()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_duplicate_reversal()": Function(owner="spa_migrator", security_definer=False),
    "spa.guard_duplicate_seal()": Function(owner="spa_migrator", security_definer=False),
    "spa.audit_duplicate_seal()": Function(owner="spa_migrator", security_definer=False),
    "spa.require_duplicate_seal()": Function(owner="spa_migrator", security_definer=False),
    # Pure encoding helper for the seal's digests; EXECUTE revoked from PUBLIC.
    "spa.dup_field(text)": Function(
        owner="spa_migrator",
        security_definer=False,
        search_path="pg_catalog",
        execute=("spa_worker",),
    ),
}

FUNCTIONS.update(
    {
        **{
            f"spa.{name}()": Function(owner="spa_migrator", security_definer=False)
            for name in (
                "guard_case_build",
                "guard_case_build_open",
                "guard_case_batch_open",
                "guard_case_revision_unsealed",
                "require_case_revision_seal",
                "guard_case_revision_seal",
                "guard_case_flag",
                "guard_case_payment",
                "guard_case_build_case",
                "guard_case_link",
                "guard_review_case",
                "guard_review_decision",
                "require_decision_transition",
                "guard_case_build_batch",
                "guard_case_build_seal",
                "audit_case_build_seal",
            )
        },
        # Evidence currency for the API, owned by its NOLOGIN reader (SPA-10, Q9).
        "spa.case_evidence_state()": Function(
            owner="spa_case_currency",
            security_definer=True,
            search_path="pg_catalog",
            execute=("spa_app", "spa_worker"),
        ),
        # Evidence provenance (migration 0012): the same reader, for the API only.
        **{
            name: Function(
                owner="spa_case_currency",
                security_definer=True,
                search_path="pg_catalog",
                execute=("spa_app",),
            )
            for name in ("spa.case_provenance(uuid,integer)", "spa.evidence_provenance()")
        },
    }
)

# The provenance functions' extra reads (owner approval 2026-12-14, R149 exception).
PROVENANCE_READS = {
    "spa.source_manifest": "licence, licence_evidence_url",
    "spa.case_payment": "tenant_id, case_id, revision_no, payment_id, credit_payment_id",
    "spa.payment": "tenant_id, id, manifest_id",
}
for _name, _cols in PROVENANCE_READS.items():
    TABLES[_name] = replace(
        TABLES[_name],
        policies=TABLES[_name].policies | {CURRENCY_POLICY},
        column_grants=TABLES[_name].column_grants
        | _columns(_cols, ("spa_case_currency",), "SELECT"),
    )

# Investigations (migration 0013): requested by people, advanced by the worker.
_A_INVESTIGATION = (
    "tenant_id, id, case_id, state, run_no, attempt, in_flight, selected_outbox_id, "
    "severity_rank, exposure, requester_directory, requester_oid, requested_by_pseudonym, "
    "restricted_class"
)
_A_INVESTIGATION_UPDATE = (
    "state, run_no, attempt, in_flight, selected_outbox_id, reason_code, severity_rank, "
    "exposure, requester_directory, requester_oid, requested_by_pseudonym, requested_at, "
    "updated_at, version"
)
_A_REQUEST_KEY = (
    "tenant_id, requester_directory, requester_oid, request_key, investigation_id, case_id, "
    "run_no, restricted_class"
)
_W_INVESTIGATION_UPDATE = (
    "state, attempt, in_flight, selected_outbox_id, reason_code, updated_at, version"
)
TABLES["spa.investigation"] = Table(
    "tenant",
    policies=_CLASSIFIED_POLICIES,
    grants=_BOTH_READ,
    column_grants=frozenset(
        _columns(_A_INVESTIGATION, ("spa_app",), "INSERT")
        | _columns(_A_INVESTIGATION_UPDATE, ("spa_app",), "UPDATE")
        | _columns(_W_INVESTIGATION_UPDATE, ("spa_worker",), "UPDATE")
    ),
    foreign_keys=frozenset(
        {
            TENANT_FK,
            (
                ("tenant_id", "case_id", "restricted_class"),
                "spa.review_case",
                ("tenant_id", "id", "restricted_class"),
                "a",
            ),
        }
    ),
    classification="dependent",
    class_parent="spa.review_case",
)
TABLES["spa.investigation_request"] = Table(
    "tenant",
    policies=_CLASSIFIED_POLICIES,
    grants=frozenset({("spa_app", "SELECT")}),
    column_grants=frozenset(_columns(_A_REQUEST_KEY, ("spa_app",), "INSERT")),
    foreign_keys=frozenset(
        {
            TENANT_FK,
            (
                ("tenant_id", "investigation_id", "case_id", "restricted_class"),
                "spa.investigation",
                ("tenant_id", "id", "case_id", "restricted_class"),
                "a",
            ),
        }
    ),
    classification="dependent",
    class_parent="spa.investigation",
)

# The hosted window's state: read by the runtime roles, changed only through
# spa.window_transition (its NOLOGIN owner, for the migrator).
_WINDOW_READERS = ("spa_app", "spa_worker", "spa_dispatcher", "spa_window_owner")
TABLES["spa.window_state"] = Table(
    "shared",
    column_grants=frozenset(
        _columns("state, epoch, seq", _WINDOW_READERS, "SELECT")
        | _columns("state, epoch, seq, changed_at, changed_by", ("spa_window_owner",), "UPDATE")
    ),
)
FUNCTIONS.update(
    {
        "spa.window_transition(bigint,text,uuid)": Function(
            owner="spa_window_owner", security_definer=True, execute=("spa_migrator",)
        ),
        "spa.window_admit(boolean)": Function(
            owner="spa_window_owner",
            security_definer=False,
            execute=("spa_app", "spa_dispatcher", "spa_worker"),
        ),
    }
)

# The agent's views (migration 0014): owned by their NOLOGIN owner, read by the agent role
# alone. The owner reads only these source columns, through SELECT-only tenant policies.
AGENT_VIEW_POLICY: Policy = (
    "agent_view_read", "PERMISSIVE", ("spa_view_owner",), "SELECT", TENANT_EXPR, None,
)  # fmt: skip
AGENT_VIEW_READS = {
    "spa.case_revision": (
        "tenant_id, case_id, revision_no, family, severity, amount, n, m, exposure, reasons, "
        "restricted_class"
    ),
    "spa.case_payment": (
        "tenant_id, case_id, revision_no, payment_id, role, gross, reversal_status, "
        "reversal_source, credit_payment_id, restricted_class"
    ),
    "spa.case_flag": (
        "tenant_id, case_id, revision_no, pair_key, rule, disposition, earlier_payment_id, "
        "later_payment_id, reversal_status, credit_payment_id, severity, restricted_class"
    ),
    "spa.payment": (
        "tenant_id, id, manifest_id, payment_date, period, record_number, source, supplier_name"
    ),
    "spa.source_manifest": "tenant_id, id, licence, licence_evidence_url",
}
for _name, _cols in AGENT_VIEW_READS.items():
    TABLES[_name] = replace(
        TABLES[_name],
        policies=TABLES[_name].policies | {AGENT_VIEW_POLICY},
        column_grants=TABLES[_name].column_grants | _columns(_cols, ("spa_view_owner",), "SELECT"),
    )
for _name, _source in (
    ("spa.agent_case", "spa.case_revision"),
    ("spa.agent_member", "spa.case_payment"),
    ("spa.agent_flag", "spa.case_flag"),
    ("spa.agent_rule", "spa.case_payment"),  # migration 0021
):
    TABLES[_name] = Table(
        "barrier",
        grants=frozenset({("spa_agent_ro", "SELECT")}),
        class_source=_source,
        owner="spa_view_owner",
    )
# The rule lookup's fixed query embeddings (migration 0021): shared, with no class.
TABLES["spa.agent_rule_query"] = Table(
    "barrier", grants=frozenset({("spa_agent_ro", "SELECT")}), owner="spa_view_owner"
)

# The case file (migration 0015): the worker writes it; the app reads only a published draft
# (any in the tenant since 0016, the service deciding who); the agent role reads nothing.
_RUN_KEY = ("tenant_id", "run_id", "investigation_id", "case_id", "revision_no", "restricted_class")
_RUN_FK: ForeignKey = (_RUN_KEY, "spa.agent_run", _RUN_KEY, "a")
_W_RUN_READ = (
    "tenant_id, run_id, investigation_id, case_id, revision_no, restricted_class, run_no, "
    "attempt, requester_directory, requester_oid, case_status, case_version, build_id, "
    "build_generation, approval_digest, runner_outcome"
)
_W_RUN_OUTCOME = (
    "runner_outcome, outcome_code, failure_codes, model, model_calls, tool_calls, "
    "prompt_tokens, completion_tokens, reasoning_tokens, reserved_micro, settled_micro, "
    "latency_ms, generated_at"
)
_W_DRAFT_READ = "tenant_id, run_id, status, revision_no, case_version, build_id, candidate_digest"
_A_DRAFT_READ = (
    "tenant_id, run_id, status, requester_directory, requester_oid, assessment, claims, "
    "reasoning, missing, next_steps, limitations, model, prompt_version, generated_at, "
    "revision_no, build_id, case_version"
)
DRAFT_PUBLISHED_POLICY: Policy = (
    "draft_published_only",
    "RESTRICTIVE",
    ("spa_app",),
    "SELECT",
    "(status = 'PUBLISHED'::text)",
    None,
)
_WORKER_INSERT = frozenset({("spa_worker", "INSERT")})
TABLES["spa.agent_run"] = Table(
    "tenant",
    policies=_CLASSIFIED_POLICIES,
    grants=_WORKER_INSERT,
    column_grants=frozenset(
        _columns(_W_RUN_READ, ("spa_worker",), "SELECT")
        | _columns(_W_RUN_OUTCOME, ("spa_worker",), "UPDATE")
    ),
    foreign_keys=frozenset(
        {
            TENANT_FK,
            (
                ("tenant_id", "investigation_id", "case_id", "restricted_class"),
                "spa.investigation",
                ("tenant_id", "id", "case_id", "restricted_class"),
                "a",
            ),
        }
    ),
    classification="dependent",
    class_parent="spa.investigation",
)
TABLES["spa.evidence_registration"] = Table(
    "tenant",
    policies=_CLASSIFIED_POLICIES,
    grants=_WORKER_INSERT,
    column_grants=frozenset(_columns("tenant_id, run_id, evidence_id", ("spa_worker",), "SELECT")),
    foreign_keys=frozenset({TENANT_FK, _RUN_FK}),
    classification="dependent",
    class_parent="spa.agent_run",
)
TABLES["spa.case_file_draft"] = Table(
    "tenant",
    policies=_CLASSIFIED_POLICIES | {DRAFT_PUBLISHED_POLICY},
    grants=_WORKER_INSERT,
    column_grants=frozenset(
        _columns(_W_DRAFT_READ, ("spa_worker",), "SELECT")
        | _columns("status, published_at", ("spa_worker",), "UPDATE")
        | _columns(_A_DRAFT_READ, ("spa_app",), "SELECT")
    ),
    foreign_keys=frozenset({TENANT_FK, _RUN_FK}),
    classification="dependent",
    class_parent="spa.agent_run",
)
for _function in ("spa.agent_run_outcome_once()", "spa.case_file_draft_publish_once()"):
    FUNCTIONS[_function] = Function(owner="spa_migrator", security_definer=False)

# Payment anomalies (SPA-16, migration 0020): worker runs and cases, people's decisions.
_W_ANOMALY_RUN = (
    "tenant_id, id, manifest_id, source, period, rule_version, rule_fingerprint, "
    "dup_run_id, slots, snapshot_digest, company_digest, company_watermark, company_rows, "
    "counts, outcome"
)
_W_ANOMALY_FLAG = (
    "tenant_id, id, run_id, payment_id, kind, severity, outcomes, reversal, credit_id, "
    "amount, digest, exposure, credit_unresolved"
)
_W_ANOMALY_CASE = (
    "tenant_id, id, case_key, payment_id, source, period, status, version, head_run_id, "
    "digest, kinds, severity, exposure, credit_unresolved"
)
_W_ANOMALY_CASE_UPDATE = (
    "status, version, head_run_id, digest, kinds, severity, exposure, credit_unresolved, updated_at"
)
_A_ANOMALY_DECISION = (
    "tenant_id, id, case_id, case_version, head_run_id, digest, decision, actor_directory, "
    "actor_oid, actor_pseudonym, actor_role, label_source, label_kind, rule_fingerprint, "
    "idempotency_key, request_digest"
)
ANOMALY_CURRENCY_READS = {
    "spa.anomaly_run": (
        "tenant_id, id, manifest_id, source, period, dup_run_id, slots, company_watermark, "
        "company_rows, sealed_at"
    ),
    "spa.supplier_company": "tenant_id, created_at",
    "spa.company_check": "tenant_id, checked_at",
}
"""The currency role's reads for ``spa.anomaly_evidence_state()``."""
ANOMALY_SEAL_READS = {"spa.duplicate_run_seal": "sealed_at"}
"""Plus the seal time, on a table that already admits the currency role."""
_ANOMALY_RUN_FK: ForeignKey = (("tenant_id", "run_id"), "spa.anomaly_run", ("tenant_id", "id"), "a")
TABLES.update(
    {
        "spa.anomaly_run": Table(
            "tenant",
            policies=_CASE_POLICIES | {CURRENCY_POLICY},
            grants=_BOTH_READ,
            column_grants=frozenset(
                _columns(_W_ANOMALY_RUN, ("spa_worker",), "INSERT")
                | _columns(
                    ANOMALY_CURRENCY_READS["spa.anomaly_run"], ("spa_case_currency",), "SELECT"
                )
            ),
            foreign_keys=frozenset(
                {
                    TENANT_FK,
                    (
                        ("tenant_id", "manifest_id", "source", "period"),
                        "spa.source_manifest",
                        ("tenant_id", "id", "source", "period"),
                        "a",
                    ),
                    (("tenant_id", "dup_run_id"), "spa.duplicate_run", ("tenant_id", "id"), "a"),
                }
            ),
        ),
        "spa.anomaly_flag": _case_table(
            _W_ANOMALY_FLAG,
            {_ANOMALY_RUN_FK, _payment_fk("payment_id"), _payment_fk("credit_id")},
        ),
        "spa.anomaly_case": _case_table(
            _W_ANOMALY_CASE,
            {
                _payment_fk("payment_id"),
                (
                    ("tenant_id", "head_run_id", "source", "period"),
                    "spa.anomaly_run",
                    ("tenant_id", "id", "source", "period"),
                    "a",
                ),
            },
            extra_columns=_columns(_W_ANOMALY_CASE_UPDATE, ("spa_worker",), "UPDATE")
            | _columns("status, version, updated_at", ("spa_app",), "UPDATE"),
        ),
        "spa.anomaly_decision": Table(
            "tenant",
            policies=_CASE_POLICIES,
            grants=_BOTH_READ,
            column_grants=frozenset(_columns(_A_ANOMALY_DECISION, ("spa_app",), "INSERT")),
            foreign_keys=frozenset(
                {
                    TENANT_FK,
                    (("tenant_id", "case_id"), "spa.anomaly_case", ("tenant_id", "id"), "a"),
                    (("tenant_id", "head_run_id"), "spa.anomaly_run", ("tenant_id", "id"), "a"),
                }
            ),
        ),
    }
)
for _name in ("spa.supplier_company", "spa.company_check"):
    TABLES[_name] = replace(
        TABLES[_name],
        policies=TABLES[_name].policies | {CURRENCY_POLICY},
        column_grants=TABLES[_name].column_grants
        | _columns(ANOMALY_CURRENCY_READS[_name], ("spa_case_currency",), "SELECT"),
    )
TABLES["spa.duplicate_run_seal"] = replace(
    TABLES["spa.duplicate_run_seal"],
    column_grants=TABLES["spa.duplicate_run_seal"].column_grants
    | _columns(ANOMALY_SEAL_READS["spa.duplicate_run_seal"], ("spa_case_currency",), "SELECT"),
)
FUNCTIONS.update(
    {
        **{
            f"spa.{name}()": Function(owner="spa_migrator", security_definer=False)
            for name in (
                "guard_anomaly_case",
                "guard_anomaly_decision",
                "require_anomaly_transition",
            )
        },
        "spa.anomaly_evidence_state()": Function(
            owner="spa_case_currency",
            security_definer=True,
            search_path="pg_catalog",
            execute=("spa_app", "spa_worker"),
        ),
    }
)

# The checkpoint role reads every relation, for the full logical backup, and nothing else.
for _name, _table in list(TABLES.items()):
    TABLES[_name] = replace(_table, grants=_table.grants | {("spa_checkpoint", "SELECT")})

# Company evidence is a root fixed to STANDARD, like duplicate flags; screening rows are
# roots fixed to SCREENING.
CLASSIFICATION_ROOTS = frozenset(
    {
        "spa.review_case",
        "spa.duplicate_flag",
        "spa.company_check",
        "spa.supplier_company",
        "spa.screening_run",
        "spa.screening_result",
        "spa.screening_case",
        "spa.screening_hit",
        "spa.screening_decision",
    }
)
"""The only tables allowed to set their own class. Every other classified table is a
dependent of one of these, directly or not."""

FUTURE = {
    # Tables later PRs add, with their own registry entries and template checks.
    "spa.fanout_root": "scheduled list refresh (Later: on-demand loads need no fan-out)",
    "spa.document_asset": "SPA-28 (scanner functions)",
}
"""Planned tables. Each is absent today; adding one without a registry entry fails."""

FUTURE_FUNCTIONS = {
    # The scanner's only write path (errata E1.4), owned by a dedicated NOLOGIN role
    # with a fixed search_path and EXECUTE for spa_scanner alone. Documented here;
    # created and tested with their behaviour in SPA-28, never as placeholders.
    "scan.acquire(outbox_id uuid)": "SPA-28",
    "scan.renew(outbox_id uuid, gen bigint)": "SPA-28",
    "scan.complete(outbox_id uuid, gen bigint, sha256 bytea, blob_gen text, engine text, "
    "sig_version text, sig_date date, verdict text, inspection text)": "SPA-28",
    "scan.fail(outbox_id uuid, gen bigint, reason text)": "SPA-28",
}
"""Planned functions. None exists yet, and the ``scan`` schema doesn't either."""
