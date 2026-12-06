"""Duplicate and near-duplicate payment candidates: run-scoped immutable evidence (FR-4).

Revision ID: 0007
Revises: 0006

One ``duplicate_run`` per target version and exact input snapshot. Its children, all
insert-only, are the snapshot's slots (absent months included), the flags it owns (pairs
whose later payment is in the target) and the target payments' reversal evidence. A run
is **published** by its ``duplicate_run_seal``: the seal is refused unless the slot set is
exactly the derived scope and still current, the snapshot digest, the counts and the
evidence digest all recompute from the stored rows, and it writes the run's one audit
event. A deferred check refuses any run that would commit without its seal (empty runs
too), and no child row is accepted once a seal exists. Nothing compares transaction ids,
so the invariant holds after freezing, dump and restore.

The pair set's completeness and nearest-earlier choice are the application's (tests and an
independent oracle prove them); every stored attribute the database can derive from the
pinned payments is checked here. Rows are never shared between runs: a later run writes
its own evidence, and only a run whose whole snapshot is current is read as current.
"""

# SQL here is assembled from module constants only, never from input.
# ruff: noqa: S608

from alembic import op

from spa.db.rls import classification_column, classification_policy, forced_rls, tenant_policy

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None

FINGERPRINT = "70e26b24f2075df52d912899adf0b0b2c90c9ab1d453ec8176a1c30058a70259"
"""``dup/1``. Another rule or parameter is another rule version, so another migration."""
NAME_FINGERPRINT = "bdb70b4621066e11574ad03db140f836838d82a4f9309c8b233cc3e222d0d403"
HEX = "text NOT NULL CHECK ({0} ~ '^[0-9a-f]{{64}}$')"
COUNT = "integer NOT NULL CHECK ({0} >= 0)"

DB_COUNTS = (
    "slots", "gap_slots", "flags", "rule1_flags", "rule2_flags", "rule3_flags", "rule4_flags",
    "suppressed", "reversal_rows", "matched", "contested", "ambiguous", "incomplete_rows",
)  # fmt: skip
"""Recounted by the seal from the stored rows."""
APP_COUNTS = (
    "eligible", "below_floor_pairs", "below_floor_amount", "swap_not_checked", "unaligned",
    "gap_payments", "reversal_none", "reversal_incomplete_unseen",
)  # fmt: skip
"""Computed by the application over rows that aren't stored; covered by the digest."""
COUNTS = DB_COUNTS + APP_COUNTS

RULES = (
    "SAME_SUPPLIER_REFERENCE", "SAME_SUPPLIER_NEAR_REFERENCE", "SAME_SUPPLIER_WINDOW",
    "NEAR_ALIAS_WINDOW",
)  # fmt: skip
STATES = ("CURRENT_RESOLVED", "CURRENT_UNRESOLVED", "PENDING", "UNAVAILABLE", "ABSENT")
REVERSALS = ("AMBIGUOUS_CREDIT", "CONTESTED", "INCOMPLETE", "MATCHED", "NONE")


def _in(column: str, values: tuple[str, ...]) -> str:
    return f"{column} IN ({', '.join(repr(v) for v in values)})"


def _count_columns() -> str:
    return ",\n        ".join(
        "below_floor_amount numeric(20,2) NOT NULL CHECK (below_floor_amount >= 0)"
        if c == "below_floor_amount"
        else f"{c} {COUNT.format(c)}"
        for c in COUNTS
    )


TABLES = [
    # The approved source policies, by value: an unapproved source or policy can't be
    # stored at all. Leeds: LINE_ID, dated up to 92 days early, never late; the read
    # scope is 123 days each way (design §14.6).
    f"""CREATE TABLE spa.duplicate_run (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        id uuid NOT NULL,
        source text NOT NULL,
        period date NOT NULL,
        manifest_id uuid NOT NULL,
        rule_version text NOT NULL CHECK (rule_version = 'dup/1'),
        rule_fingerprint text NOT NULL CHECK (rule_fingerprint = '{FINGERPRINT}'),
        reference_semantics text NOT NULL,
        a_back integer NOT NULL,
        a_fwd integer NOT NULL,
        back_days integer NOT NULL,
        fwd_days integer NOT NULL,
        caps_fingerprint {HEX.format("caps_fingerprint")},
        snapshot_digest {HEX.format("snapshot_digest")},
        evidence_digest {HEX.format("evidence_digest")},
        {_count_columns()},
        detected_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, id),
        UNIQUE (tenant_id, source, manifest_id, rule_fingerprint, snapshot_digest),
        FOREIGN KEY (tenant_id, manifest_id, source, period)
            REFERENCES spa.source_manifest (tenant_id, id, source, period),
        CHECK ((source, reference_semantics, a_back, a_fwd, back_days, fwd_days)
               = ('leeds-spending', 'LINE_ID', 92, 0, 123, 123)),
        CHECK (flags = rule1_flags + rule2_flags + rule3_flags + rule4_flags),
        CHECK (suppressed <= flags),  -- per pair; matched counts payments (§15.2)
        CHECK (reversal_rows = matched + contested + ambiguous + incomplete_rows),
        CHECK (gap_slots < slots)
    )""",
    f"""CREATE TABLE spa.duplicate_run_slot (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        run_id uuid NOT NULL,
        source text NOT NULL,
        period date NOT NULL CHECK (period = date_trunc('month', period)::date),
        state text NOT NULL CHECK ({_in("state", STATES)}),
        manifest_id uuid,
        rule_version text CHECK (rule_version = 'name-norm/1'),
        rule_fingerprint text CHECK (rule_fingerprint = '{NAME_FINGERPRINT}'),
        PRIMARY KEY (tenant_id, run_id, period),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.duplicate_run (tenant_id, id),
        FOREIGN KEY (tenant_id, manifest_id, source, period)
            REFERENCES spa.source_manifest (tenant_id, id, source, period),
        CHECK ((state = 'ABSENT') = (manifest_id IS NULL)),
        CHECK ((state = 'CURRENT_RESOLVED') = (rule_version IS NOT NULL)),
        CHECK ((rule_version IS NULL) = (rule_fingerprint IS NULL))
    )""",
    # One row per target payment with credit evidence; a matched credit is unique per run.
    # Counts consistent with the status (design §15.2): INCOMPLETE and CONTESTED rows have
    # no possible-only relation, a MATCHED row exactly one strong relation.
    f"""CREATE TABLE spa.duplicate_reversal (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        run_id uuid NOT NULL,
        payment_id uuid NOT NULL,
        status text NOT NULL CHECK ({_in("status", REVERSALS[:4])}),
        strong_count {COUNT.format("strong_count")},
        possible_count {COUNT.format("possible_count")},
        credit_payment_id uuid,
        PRIMARY KEY (tenant_id, run_id, payment_id),
        UNIQUE (tenant_id, run_id, payment_id, status, credit_payment_id),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.duplicate_run (tenant_id, id),
        FOREIGN KEY (tenant_id, payment_id) REFERENCES spa.payment (tenant_id, id),
        FOREIGN KEY (tenant_id, credit_payment_id) REFERENCES spa.payment (tenant_id, id),
        CHECK ((status = 'MATCHED') = (credit_payment_id IS NOT NULL)),
        CHECK (status <> 'MATCHED' OR (strong_count = 1 AND possible_count = 0)),
        CHECK (status <> 'INCOMPLETE' OR (strong_count = 1 AND possible_count = 0)),
        CHECK (status <> 'CONTESTED' OR (strong_count >= 1 AND possible_count = 0)),
        CHECK (status <> 'AMBIGUOUS_CREDIT' OR possible_count >= 1)
    )""",
    "CREATE UNIQUE INDEX duplicate_reversal_credit_once ON spa.duplicate_reversal "
    "(tenant_id, run_id, credit_payment_id) WHERE status = 'MATCHED'",
    f"""CREATE TABLE spa.duplicate_flag (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        run_id uuid NOT NULL,
        pair_key {HEX.format("pair_key")},
        rule text NOT NULL CHECK ({_in("rule", RULES)}),
        earlier_payment_id uuid NOT NULL,
        later_payment_id uuid NOT NULL,
        earlier_manifest_id uuid NOT NULL,
        later_manifest_id uuid NOT NULL,
        earlier_supplier_id uuid NOT NULL,
        later_supplier_id uuid NOT NULL,
        amount numeric(14,2) NOT NULL CHECK (amount > 0 AND amount <> 'NaN'),
        day_gap integer NOT NULL CHECK (day_gap >= 0),
        reference_relation text NOT NULL CHECK (reference_relation IN ('LINE_ID', 'MISSING',
            'EQUAL', 'UNUSABLE', 'FORMAT_VARIANT', 'TRANSPOSITION', 'DIFFERENT')),
        expense_relation text NOT NULL
            CHECK (expense_relation IN ('EQUAL', 'DIFFERENT', 'MISSING')),
        reversal_status text NOT NULL CHECK ({_in("reversal_status", REVERSALS)}),
        credit_payment_id uuid,
        gap_boundary boolean NOT NULL,
        unaligned boolean NOT NULL,
        severity text NOT NULL CHECK (severity IN ('HIGH', 'MEDIUM', 'LOW')),
        disposition text NOT NULL CHECK (disposition IN ('CANDIDATE', 'SUPPRESSED_REVERSAL')),
        {classification_column()},
        PRIMARY KEY (tenant_id, run_id, pair_key),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.duplicate_run (tenant_id, id),
        FOREIGN KEY (tenant_id, earlier_payment_id) REFERENCES spa.payment (tenant_id, id),
        FOREIGN KEY (tenant_id, later_payment_id) REFERENCES spa.payment (tenant_id, id),
        FOREIGN KEY (tenant_id, earlier_supplier_id) REFERENCES spa.supplier (tenant_id, id),
        FOREIGN KEY (tenant_id, later_supplier_id) REFERENCES spa.supplier (tenant_id, id),
        -- A suppression cites its allocation by key, the status a real column (R56-I02).
        FOREIGN KEY (tenant_id, run_id, later_payment_id, reversal_status, credit_payment_id)
            REFERENCES spa.duplicate_reversal
                (tenant_id, run_id, payment_id, status, credit_payment_id),
        -- Fixed class: duplicate evidence is STANDARD, never SCREENING (R54-Q6).
        CHECK (restricted_class = 'STANDARD'),
        CHECK (earlier_payment_id <> later_payment_id),
        CHECK ((credit_payment_id IS NOT NULL) = (reversal_status = 'MATCHED')),
        CHECK ((disposition = 'SUPPRESSED_REVERSAL') = (reversal_status = 'MATCHED')),
        CHECK ((rule = 'NEAR_ALIAS_WINDOW') = (earlier_supplier_id <> later_supplier_id)),
        CHECK (day_gap <= CASE WHEN rule IN ('SAME_SUPPLIER_REFERENCE',
            'SAME_SUPPLIER_NEAR_REFERENCE') THEN 92 ELSE 14 END),
        CHECK (rule <> 'SAME_SUPPLIER_WINDOW' OR amount >= 500.00),
        CHECK (severity = CASE
            WHEN rule IN ('SAME_SUPPLIER_REFERENCE', 'SAME_SUPPLIER_NEAR_REFERENCE') THEN 'HIGH'
            WHEN rule = 'NEAR_ALIAS_WINDOW' THEN 'MEDIUM'
            WHEN amount >= 5000.00 AND reference_relation <> 'DIFFERENT' THEN 'MEDIUM'
            ELSE 'LOW' END)
    )""",
    f"""CREATE TABLE spa.duplicate_run_seal (
        tenant_id uuid NOT NULL REFERENCES spa.tenant (id),
        run_id uuid NOT NULL,
        evidence_digest {HEX.format("evidence_digest")},
        flags {COUNT.format("flags")},
        reversal_rows {COUNT.format("reversal_rows")},
        sealed_at timestamptz NOT NULL DEFAULT clock_timestamp(),
        PRIMARY KEY (tenant_id, run_id),
        FOREIGN KEY (tenant_id, run_id) REFERENCES spa.duplicate_run (tenant_id, id)
    )""",
]

# One field of the canonical encoding (spa.domain.duplicates.field_bytes): a NULL marker,
# or a presence marker, the UTF-8 length as 4 bytes and the bytes.
FIELD = """CREATE FUNCTION spa.dup_field(value text) RETURNS bytea
    LANGUAGE sql IMMUTABLE PARALLEL SAFE SET search_path = pg_catalog AS $$
    SELECT CASE WHEN value IS NULL THEN '\\x00'::bytea
                ELSE '\\x01'::bytea || int4send(octet_length(convert_to(value, 'UTF8')))
                     || convert_to(value, 'UTF8') END
$$"""


def _b(expr: str) -> str:
    return f"CASE WHEN {expr} THEN 't' ELSE 'f' END"


def _fields(*exprs: str) -> str:
    return " || ".join(f"spa.dup_field(({e})::text)" for e in exprs)


_FLAG_BYTES = _fields(
    "f.pair_key", "f.rule", "f.earlier_payment_id", "f.later_payment_id",
    "f.earlier_manifest_id", "f.later_manifest_id", "f.earlier_supplier_id",
    "f.later_supplier_id", "f.amount", "f.day_gap", "f.reference_relation",
    "f.expense_relation", "f.reversal_status", "f.credit_payment_id", _b("f.gap_boundary"),
    _b("f.unaligned"), "f.severity", "f.disposition",
)  # fmt: skip
_REVERSAL_BYTES = _fields(
    "v.payment_id", "v.status", "v.strong_count", "v.possible_count", "v.credit_payment_id"
)
_SLOT_BYTES = _fields(
    "d.source", "to_char(d.period, 'YYYY-MM-DD')", "d.state", "d.manifest_id",
    "d.rule_version", "d.rule_fingerprint",
)  # fmt: skip
_RUN_BYTES = _fields(
    "r.tenant_id", "r.source", "r.manifest_id", "r.rule_fingerprint", "r.snapshot_digest",
    *(f"r.{c}" for c in COUNTS),
)  # fmt: skip


def _supplier(alias: str, payment: str, tenant: str) -> str:
    # A payment's resolved supplier, as payment_supplier derives it: three full-key probes.
    return f"""LEFT JOIN LATERAL (
            SELECT a.name_key FROM spa.supplier_alias a
             WHERE a.tenant_id = {tenant} AND a.rule_version = 'name-norm/1'
               AND a.exact_name = {payment}.supplier_name COLLATE "C" LIMIT 1) {alias}_a ON true
          LEFT JOIN LATERAL (
            SELECT k.exclusion FROM spa.supplier_key k
             WHERE k.tenant_id = {tenant} AND k.rule_version = 'name-norm/1'
               AND k.name_key = {alias}_a.name_key LIMIT 1) {alias}_k ON true
          LEFT JOIN LATERAL (
            SELECT CASE WHEN {alias}_k.exclusion IS NULL THEN s.id END AS id
              FROM spa.supplier s
             WHERE s.tenant_id = {tenant} AND s.origin_rule_version = 'name-norm/1'
               AND s.origin_key = {alias}_a.name_key LIMIT 1) {alias} ON true"""


def _payment(alias: str, column: str, tenant: str) -> str:
    return f"""LEFT JOIN LATERAL (
            SELECT p.id, p.manifest_id, p.period, p.record_number, p.payment_date, p.amount,
                   p.reference, p.expense_type, p.supplier_name
              FROM spa.payment p WHERE p.tenant_id = {tenant} AND p.id = {column}
             LIMIT 1) {alias} ON true"""


def _slot(alias: str, payment: str, source: str) -> str:
    return f"""LEFT JOIN LATERAL (
            SELECT d.state, d.manifest_id FROM spa.duplicate_run_slot d
             WHERE d.tenant_id = r.tenant_id AND d.run_id = r.id AND d.period = {payment}.period
               AND d.source = {source} LIMIT 1) {alias} ON true"""


def _aligned(p: str) -> str:
    return (
        f"({p}.payment_date BETWEEN {p}.period - r.a_back "
        f"AND (({p}.period + interval '1 month')::date - 1) + r.a_fwd)"
    )


# The current state of one snapshot slot, from coverage: the state, the manifest and the
# supplier rule fingerprint, or ABSENT. {d}: the slot row alias.
def _current(d: str) -> str:
    return f"""LEFT JOIN LATERAL (
            SELECT c.manifest_id, CASE WHEN c.version_state = 'CURRENT' AND c.resolved
                        THEN 'CURRENT_RESOLVED' WHEN c.version_state = 'CURRENT'
                        THEN 'CURRENT_UNRESOLVED' ELSE c.version_state END AS state
              FROM spa.month_supplier_coverage c
             WHERE c.tenant_id = {d}.tenant_id AND c.source = {d}.source
               AND c.period = {d}.period LIMIT 1) cur ON true
          LEFT JOIN LATERAL (
            SELECT x.rule_fingerprint FROM spa.supplier_resolution x
             WHERE x.tenant_id = {d}.tenant_id AND x.manifest_id = cur.manifest_id
               AND x.rule_version = 'name-norm/1' LIMIT 1) curx ON true"""


_STALE_SLOT = """(coalesce(cur.state, 'ABSENT') IS DISTINCT FROM {d}.state
                OR cur.manifest_id IS DISTINCT FROM {d}.manifest_id
                OR (CASE WHEN cur.state = 'CURRENT_RESOLVED' THEN curx.rule_fingerprint END)
                   IS DISTINCT FROM {d}.rule_fingerprint)"""

# The guards' row checks, by statement over the inserted rows (``added``); kept as values
# so the adverse-plan tests execute exactly these queries.
FLAG_CHECK = f"""                SELECT 1 FROM added f
                  JOIN spa.duplicate_run r ON r.tenant_id = f.tenant_id AND r.id = f.run_id
                  {_payment("e", "f.earlier_payment_id", "f.tenant_id")}
                  {_payment("l", "f.later_payment_id", "f.tenant_id")}
                  {_slot("ed", "e", "r.source")}
                  {_supplier("es", "e", "f.tenant_id")}
                  {_supplier("ls", "l", "f.tenant_id")}
                 WHERE e.id IS NULL OR l.id IS NULL
                    OR l.manifest_id <> r.manifest_id OR f.later_manifest_id <> l.manifest_id
                    OR f.earlier_manifest_id <> e.manifest_id
                    OR ed.state IS DISTINCT FROM 'CURRENT_RESOLVED'
                    OR ed.manifest_id IS DISTINCT FROM e.manifest_id
                    OR e.amount <> f.amount OR l.amount <> f.amount
                    OR f.day_gap <> l.payment_date - e.payment_date
                    OR NOT (ROW(e.payment_date, e.period, e.record_number,
                                e.id::text COLLATE "C")
                            < ROW(l.payment_date, l.period, l.record_number,
                                  l.id::text COLLATE "C"))
                    OR es.id IS DISTINCT FROM f.earlier_supplier_id
                    OR ls.id IS DISTINCT FROM f.later_supplier_id
                    OR f.pair_key <> encode(sha256(spa.dup_field('dup/1') || spa.dup_field(f.rule)
                        || spa.dup_field(e.id::text) || spa.dup_field(l.id::text)), 'hex')
                    OR f.unaligned <> NOT ({_aligned("e")} AND {_aligned("l")})
                    OR f.expense_relation <> CASE
                        WHEN e.expense_type IS NULL OR l.expense_type IS NULL THEN 'MISSING'
                        WHEN e.expense_type = l.expense_type THEN 'EQUAL' ELSE 'DIFFERENT' END
                    OR (r.reference_semantics = 'LINE_ID' AND (
                        f.rule IN ('SAME_SUPPLIER_REFERENCE', 'SAME_SUPPLIER_NEAR_REFERENCE')
                        OR f.reference_relation <> CASE WHEN e.reference IS NULL
                            OR l.reference IS NULL THEN 'MISSING' ELSE 'LINE_ID' END))
                    OR (r.reference_semantics = 'SHARED_KEY'
                        AND f.reference_relation = 'LINE_ID')"""
REVERSAL_CHECK = f"""                SELECT 1 FROM added v
                  JOIN spa.duplicate_run r ON r.tenant_id = v.tenant_id AND r.id = v.run_id
                  {_payment("p", "v.payment_id", "v.tenant_id")}
                  {_payment("c", "v.credit_payment_id", "v.tenant_id")}
                  {_slot("cd", "c", "r.source")}
                  {_supplier("ps", "p", "v.tenant_id")}
                  {_supplier("cs", "c", "v.tenant_id")}
                 WHERE p.id IS NULL OR p.manifest_id <> r.manifest_id OR p.amount <= 0
                    OR ps.id IS NULL
                    OR (v.credit_payment_id IS NOT NULL AND (
                        c.id IS NULL OR c.amount <> -p.amount
                        OR c.payment_date < p.payment_date
                        OR c.payment_date > p.payment_date + 31
                        OR cs.id IS DISTINCT FROM ps.id
                        OR cd.state IS DISTINCT FROM 'CURRENT_RESOLVED'
                        OR cd.manifest_id IS DISTINCT FROM c.manifest_id
                        OR NOT {_aligned("c")} OR NOT {_aligned("p")}
                        OR (r.reference_semantics = 'SHARED_KEY'
                            AND (p.reference IS NULL OR c.reference IS DISTINCT FROM p.reference))
                    ))"""

GUARDS = [
    FIELD,
    "REVOKE ALL ON FUNCTION spa.dup_field(text) FROM PUBLIC",
    # The guards run as the inserting worker, so it alone may call the pure encoder.
    "GRANT EXECUTE ON FUNCTION spa.dup_field(text) TO spa_worker",
    # Every child row needs its committed-or-own run (the foreign key) and no seal yet.
    # A fresh statement reads the seal, so a seal committed meanwhile is seen.
    """CREATE FUNCTION spa.guard_duplicate_unsealed() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM added a JOIN spa.duplicate_run_seal s
                         ON s.tenant_id = a.tenant_id AND s.run_id = a.run_id) THEN
                RAISE EXCEPTION 'duplicate run is sealed: no evidence can be added';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_duplicate_unsealed() FROM PUBLIC",
    """CREATE FUNCTION spa.guard_duplicate_slot() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF EXISTS (SELECT 1 FROM added d JOIN spa.duplicate_run r
                         ON r.tenant_id = d.tenant_id AND r.id = d.run_id
                        WHERE d.source <> r.source) THEN
                RAISE EXCEPTION 'duplicate_run_slot source differs from its run';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_duplicate_slot() FROM PUBLIC",
    # Per flag, from the pinned payments: target ownership, slot membership, amounts,
    # dates and canonical order, resolved suppliers, the pair key, alignment, expense and
    # (for LINE_ID) reference relations. Each lookup a full-key probe (the R50 lesson).
    f"""CREATE FUNCTION spa.guard_duplicate_flag() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF EXISTS (
{FLAG_CHECK}) THEN
                RAISE EXCEPTION 'duplicate_flag doesn''t match its payments';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_duplicate_flag() FROM PUBLIC",
    # Per reversal row: the payment is a resolved positive of the target; a matched credit
    # is the same supplier, the exact negative amount, dated within 31 days on or after,
    # aligned, in a resolved slot, and (SHARED_KEY) carries an equal reference.
    f"""CREATE FUNCTION spa.guard_duplicate_reversal() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF EXISTS (
{REVERSAL_CHECK}) THEN
                RAISE EXCEPTION 'duplicate_reversal doesn''t match its payments';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_duplicate_reversal() FROM PUBLIC",
    # The publication proof. Refused unless: the slots are exactly the derived scope and
    # each equals the current state; the target is the run's resolved current version;
    # the snapshot digest, every recountable count and the evidence digest recompute;
    # every flag's reversal status agrees with its later payment's row; and the seal
    # repeats the run's digest and counts.
    f"""CREATE FUNCTION spa.guard_duplicate_seal() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        DECLARE
            r spa.duplicate_run;
            snapshot text;
            evidence text;
        BEGIN
            SELECT * INTO r FROM spa.duplicate_run
             WHERE tenant_id = NEW.tenant_id AND id = NEW.run_id;
            IF NOT FOUND THEN
                RAISE EXCEPTION 'duplicate_run_seal needs its run';
            END IF;
            IF EXISTS (
                SELECT 1 FROM generate_series(
                        date_trunc('month', (r.period - r.back_days)::timestamp),
                        date_trunc('month', (((r.period + interval '1 month')::date - 1)
                                   + r.fwd_days)::timestamp), interval '1 month') AS g (m)
                  FULL JOIN (SELECT period FROM spa.duplicate_run_slot
                              WHERE tenant_id = r.tenant_id AND run_id = r.id) d
                    ON d.period = g.m::date
                 WHERE d.period IS NULL OR g.m IS NULL) THEN
                RAISE EXCEPTION 'duplicate run slots aren''t exactly its scope';
            END IF;
            IF NOT EXISTS (
                SELECT 1 FROM spa.duplicate_run_slot d
                 WHERE d.tenant_id = r.tenant_id AND d.run_id = r.id AND d.period = r.period
                   AND d.state = 'CURRENT_RESOLVED' AND d.manifest_id = r.manifest_id) THEN
                RAISE EXCEPTION 'duplicate run target isn''t its resolved current version';
            END IF;
            IF EXISTS (
                SELECT 1 FROM spa.duplicate_run_slot d
                  {_current("d")}
                 WHERE d.tenant_id = r.tenant_id AND d.run_id = r.id
                   AND {_STALE_SLOT.format(d="d")}) THEN
                RAISE EXCEPTION 'duplicate run snapshot isn''t current';
            END IF;
            SELECT encode(sha256(coalesce(string_agg({_SLOT_BYTES}, ''::bytea
                     ORDER BY d.period), ''::bytea)), 'hex')
              INTO snapshot
              FROM spa.duplicate_run_slot d
             WHERE d.tenant_id = r.tenant_id AND d.run_id = r.id;
            IF snapshot <> r.snapshot_digest THEN
                RAISE EXCEPTION 'duplicate run snapshot digest doesn''t match its slots';
            END IF;
            IF (SELECT (count(*), count(*) FILTER (WHERE d.state <> 'CURRENT_RESOLVED'))
                  FROM spa.duplicate_run_slot d
                 WHERE d.tenant_id = r.tenant_id AND d.run_id = r.id)
               IS DISTINCT FROM (r.slots::bigint, r.gap_slots::bigint) THEN
                RAISE EXCEPTION 'duplicate run slot counts don''t match';
            END IF;
            IF (SELECT (count(*),
                        count(*) FILTER (WHERE rule = 'SAME_SUPPLIER_REFERENCE'),
                        count(*) FILTER (WHERE rule = 'SAME_SUPPLIER_NEAR_REFERENCE'),
                        count(*) FILTER (WHERE rule = 'SAME_SUPPLIER_WINDOW'),
                        count(*) FILTER (WHERE rule = 'NEAR_ALIAS_WINDOW'),
                        count(*) FILTER (WHERE disposition = 'SUPPRESSED_REVERSAL'))
                  FROM spa.duplicate_flag f WHERE f.tenant_id = r.tenant_id AND f.run_id = r.id)
               IS DISTINCT FROM (r.flags::bigint, r.rule1_flags::bigint, r.rule2_flags::bigint,
                    r.rule3_flags::bigint, r.rule4_flags::bigint, r.suppressed::bigint)
               OR (SELECT (count(*),
                        count(*) FILTER (WHERE status = 'MATCHED'),
                        count(*) FILTER (WHERE status = 'CONTESTED'),
                        count(*) FILTER (WHERE status = 'AMBIGUOUS_CREDIT'),
                        count(*) FILTER (WHERE status = 'INCOMPLETE'))
                  FROM spa.duplicate_reversal v WHERE v.tenant_id = r.tenant_id AND v.run_id = r.id)
               IS DISTINCT FROM (r.reversal_rows::bigint, r.matched::bigint, r.contested::bigint,
                    r.ambiguous::bigint, r.incomplete_rows::bigint)
               OR (NEW.flags, NEW.reversal_rows) IS DISTINCT FROM (r.flags, r.reversal_rows) THEN
                RAISE EXCEPTION 'duplicate run counts don''t match its evidence';
            END IF;
            IF EXISTS (
                SELECT 1 FROM spa.duplicate_flag f
                  LEFT JOIN LATERAL (
                    SELECT v.status, v.credit_payment_id FROM spa.duplicate_reversal v
                     WHERE v.tenant_id = f.tenant_id AND v.run_id = f.run_id
                       AND v.payment_id = f.later_payment_id LIMIT 1) v ON true
                 WHERE f.tenant_id = r.tenant_id AND f.run_id = r.id
                   AND CASE WHEN v.status IS NULL
                            THEN f.reversal_status NOT IN ('NONE', 'INCOMPLETE')
                            ELSE (v.status, v.credit_payment_id)
                                 IS DISTINCT FROM (f.reversal_status, f.credit_payment_id) END) THEN
                RAISE EXCEPTION 'duplicate_flag reversal status disagrees with its evidence';
            END IF;
            SELECT encode(sha256({_RUN_BYTES}
                     || coalesce((SELECT string_agg({_FLAG_BYTES}, ''::bytea
                                    ORDER BY f.pair_key COLLATE "C")
                                    FROM spa.duplicate_flag f
                                   WHERE f.tenant_id = r.tenant_id AND f.run_id = r.id),
                                 ''::bytea)
                     || '\\x02'::bytea
                     || coalesce((SELECT string_agg({_REVERSAL_BYTES}, ''::bytea
                                    ORDER BY v.payment_id::text COLLATE "C")
                                    FROM spa.duplicate_reversal v
                                   WHERE v.tenant_id = r.tenant_id AND v.run_id = r.id),
                                 ''::bytea)), 'hex')
              INTO evidence;
            IF evidence <> r.evidence_digest OR NEW.evidence_digest <> r.evidence_digest THEN
                RAISE EXCEPTION 'duplicate run evidence digest doesn''t match its rows';
            END IF;
            RETURN NEW;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.guard_duplicate_seal() FROM PUBLIC",
    # The run's one audit event, written by its seal: atomic with publication.
    """CREATE FUNCTION spa.audit_duplicate_seal() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            INSERT INTO spa.audit_event (tenant_id, actor_kind, actor_pseudonym, action,
                object_type, object_id, outcome, before_state, after_state)
            VALUES (NEW.tenant_id, 'SERVICE', 'service:detect', 'duplicate.detected',
                'duplicate_run', NEW.run_id, 'SUCCEEDED', 'UNSEALED', 'SEALED');
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.audit_duplicate_seal() FROM PUBLIC",
    # No run commits without its seal, zero-row runs included. Forced to fire early (SET
    # CONSTRAINTS ALL IMMEDIATE), it runs before any seal can exist, so it refuses.
    """CREATE FUNCTION spa.require_duplicate_seal() RETURNS trigger
        LANGUAGE plpgsql SET search_path = pg_catalog, pg_temp AS $$
        BEGIN
            IF NOT EXISTS (SELECT 1 FROM spa.duplicate_run_seal s
                            WHERE s.tenant_id = NEW.tenant_id AND s.run_id = NEW.id) THEN
                RAISE EXCEPTION 'duplicate run commits only with its seal';
            END IF;
            RETURN NULL;
        END
    $$""",
    "REVOKE ALL ON FUNCTION spa.require_duplicate_seal() FROM PUBLIC",
    # Named to fire before the table's other statement guards (same-event triggers run
    # in name order), so a sealed run refuses every later row for that reason first.
    *(
        f"CREATE TRIGGER {t}_0_unsealed AFTER INSERT ON spa.{t} REFERENCING NEW TABLE AS added "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.guard_duplicate_unsealed()"
        for t in ("duplicate_run_slot", "duplicate_flag", "duplicate_reversal")
    ),
    "CREATE TRIGGER duplicate_run_slot_source AFTER INSERT ON spa.duplicate_run_slot "
    "REFERENCING NEW TABLE AS added FOR EACH STATEMENT "
    "EXECUTE FUNCTION spa.guard_duplicate_slot()",
    "CREATE TRIGGER duplicate_flag_matches AFTER INSERT ON spa.duplicate_flag "
    "REFERENCING NEW TABLE AS added FOR EACH STATEMENT "
    "EXECUTE FUNCTION spa.guard_duplicate_flag()",
    "CREATE TRIGGER duplicate_reversal_matches AFTER INSERT ON spa.duplicate_reversal "
    "REFERENCING NEW TABLE AS added FOR EACH STATEMENT "
    "EXECUTE FUNCTION spa.guard_duplicate_reversal()",
    "CREATE TRIGGER duplicate_run_seal_proof BEFORE INSERT ON spa.duplicate_run_seal "
    "FOR EACH ROW EXECUTE FUNCTION spa.guard_duplicate_seal()",
    "CREATE TRIGGER duplicate_run_seal_audit AFTER INSERT ON spa.duplicate_run_seal "
    "FOR EACH ROW EXECUTE FUNCTION spa.audit_duplicate_seal()",
    "CREATE CONSTRAINT TRIGGER duplicate_run_sealed AFTER INSERT ON spa.duplicate_run "
    "DEFERRABLE INITIALLY DEFERRED FOR EACH ROW EXECUTE FUNCTION spa.require_duplicate_seal()",
]

_TABLE_NAMES = (
    "duplicate_run", "duplicate_run_slot", "duplicate_reversal", "duplicate_flag",
    "duplicate_run_seal",
)  # fmt: skip


def _immutable(name: str) -> list[str]:
    return [
        f"CREATE TRIGGER {name}_immutable BEFORE UPDATE OR DELETE ON spa.{name} "
        "FOR EACH ROW EXECUTE FUNCTION spa.reject_outcome_change()",
        f"CREATE TRIGGER {name}_no_truncate BEFORE TRUNCATE ON spa.{name} "
        "FOR EACH STATEMENT EXECUTE FUNCTION spa.reject_outcome_change()",
    ]


VIEWS = [
    # Sealed runs whose every snapshot slot equals the current state, absent months
    # included. Read per explicit tenant and target manifest. A superseded target, a
    # changed or newly resolved slot: no row, so never current; no stale fallback.
    f"""CREATE VIEW spa.duplicate_current_run WITH (security_invoker = true) AS
        SELECT r.tenant_id, r.id AS run_id, r.source, r.period, r.manifest_id,
               r.rule_fingerprint, r.snapshot_digest, r.evidence_digest, r.slots, r.gap_slots,
               r.flags, r.suppressed, r.reversal_rows, r.detected_at
          FROM spa.duplicate_run r
          JOIN spa.duplicate_run_seal s ON s.tenant_id = r.tenant_id AND s.run_id = r.id
         WHERE NOT EXISTS (
                SELECT 1 FROM spa.duplicate_run_slot d
                  {_current("d")}
                 WHERE d.tenant_id = r.tenant_id AND d.run_id = r.id
                   AND {_STALE_SLOT.format(d="d")})""",
    "COMMENT ON VIEW spa.duplicate_current_run IS 'Read with an explicit tenant and target "
    "manifest. At most one row per target: the run whose whole snapshot is current.'",
    """CREATE VIEW spa.duplicate_current_flag WITH (security_invoker = true) AS
        SELECT f.* FROM spa.duplicate_flag f
          JOIN spa.duplicate_current_run c ON c.tenant_id = f.tenant_id AND c.run_id = f.run_id""",
]

INSERTS = {
    "duplicate_run": (
        "tenant_id, id, source, period, manifest_id, rule_version, rule_fingerprint, "
        "reference_semantics, a_back, a_fwd, back_days, fwd_days, caps_fingerprint, "
        "snapshot_digest, evidence_digest, " + ", ".join(COUNTS)
    ),
    "duplicate_run_slot": (
        "tenant_id, run_id, source, period, state, manifest_id, rule_version, rule_fingerprint"
    ),
    "duplicate_reversal": (
        "tenant_id, run_id, payment_id, status, strong_count, possible_count, credit_payment_id"
    ),
    "duplicate_flag": (
        "tenant_id, run_id, pair_key, rule, earlier_payment_id, later_payment_id, "
        "earlier_manifest_id, later_manifest_id, earlier_supplier_id, later_supplier_id, "
        "amount, day_gap, reference_relation, expense_relation, reversal_status, "
        "credit_payment_id, gap_boundary, unaligned, severity, disposition, restricted_class"
    ),
    "duplicate_run_seal": "tenant_id, run_id, evidence_digest, flags, reversal_rows",
}

GRANTS = [
    *(f"GRANT SELECT, INSERT ({cols}) ON spa.{t} TO spa_worker" for t, cols in INSERTS.items()),
    "GRANT SELECT ON spa.duplicate_current_run, spa.duplicate_current_flag TO spa_worker",
]

_KEEP = [
    f"ALTER TABLE spa.{t} ADD CONSTRAINT {t}_downgrade_refused CHECK (false)" for t in _TABLE_NAMES
]


def _execute(statements: list[str]) -> None:
    bind = op.get_bind()
    for statement in statements:
        bind.exec_driver_sql(statement)


def upgrade() -> None:
    """Add the duplicate-detection tables, their guards, seal, views and grants."""
    security: list[str] = []
    for name in _TABLE_NAMES:
        security += [*forced_rls(f"spa.{name}"), tenant_policy(f"spa.{name}")]
    # A fixed-class STANDARD evidence root (owner-approved, R54-Q6): the class policy too.
    security.append(classification_policy("spa.duplicate_flag"))
    immutable = [s for name in _TABLE_NAMES for s in _immutable(name)]
    _execute([*TABLES, *GUARDS, *immutable, *security, *VIEWS, *GRANTS])


def downgrade() -> None:
    """Remove what ``upgrade`` added; refuse if any duplicate row exists."""
    _execute(
        [
            *_KEEP,
            "DROP VIEW spa.duplicate_current_flag",
            "DROP VIEW spa.duplicate_current_run",
            "DROP TABLE spa.duplicate_run_seal",
            "DROP TABLE spa.duplicate_flag",
            "DROP TABLE spa.duplicate_reversal",
            "DROP TABLE spa.duplicate_run_slot",
            "DROP TABLE spa.duplicate_run",
            "DROP FUNCTION spa.require_duplicate_seal()",
            "DROP FUNCTION spa.audit_duplicate_seal()",
            "DROP FUNCTION spa.guard_duplicate_seal()",
            "DROP FUNCTION spa.guard_duplicate_reversal()",
            "DROP FUNCTION spa.guard_duplicate_flag()",
            "DROP FUNCTION spa.guard_duplicate_slot()",
            "DROP FUNCTION spa.guard_duplicate_unsealed()",
            "DROP FUNCTION spa.dup_field(text)",
        ]
    )
