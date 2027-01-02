# Data model, roles and row-level security

This page describes the schema foundation that exists today: the database roles, the
tenant isolation template, the identity tables, sessions and step-up challenges, the
outbox metadata tables, the audit table, council ingestion, normalized payments and
suppliers. Other business tables (cases, screening results) arrive with their features
and use the same template; they're listed at the end as **planned**.

Everything here runs against real PostgreSQL 16 in CI, as the real login roles.

## Roles

No role is a superuser, creates databases or creates roles. One role bypasses
row-level security: `spa_checkpoint`, which only reads, and only logs in for the full
backup when a hosted window closes (see [window state](#window-state-and-checkpoints)).
Any login role may be fenced with `NOLOGIN`; a role that never logs in may never be given
`LOGIN`.

| Role | Logs in | Purpose | Reaches today |
| --- | --- | --- | --- |
| `spa_migrator` | yes | Owns the schema; used only by migrations | Everything it owns, still bound by forced RLS |
| `spa_app` | yes | API request use cases | Tenant rows of the selected tenant; sessions and challenges; the bootstrap and lock functions; outbox metadata and the columns replay and fail change; `payment` (read only, under the engagement policy); supplier identity evidence and the spelling-to-supplier columns (read only) |
| `spa_worker` | yes | Queue worker, retention and council ingestion | As `spa_app`, plus the outbox lease, outcome and failure columns, `processed_event`, poison obligations, retention deletes in the selected tenant, the lock function, and the ingestion and normalization tables (import runs, source manifests, raw staging, rejections and the current-version views), which no other runtime role can reach |
| `spa_dispatcher` | yes | Outbox sweep and poison publication | Outbox **metadata columns** in every tenant, and the tenant and dedup key of `processed_event`; nothing else |
| `spa_scanner` | yes | Document scan job | Nothing yet (its constrained functions are planned) |
| `spa_auth_owner` | no | Owns `auth.my_memberships()` and `auth.lock_my_membership()` | The token subject's own active membership rows; a lock-only `UPDATE` policy that permits no change |
| `spa_view_owner` | no | Owns the agent views | The source columns those views list, through `SELECT`-only tenant policies |
| `spa_agent_ro` | no | Agent tool reads; entered by the worker with `SET ROLE` | `SELECT` on the three agent views; nothing else |
| `spa_checkpoint` | only to back up | The full logical backup at window close; restore verification | `SELECT` on every table, view and sequence in both schemas, every tenant (`BYPASSRLS`); nothing else, no function `EXECUTE` |
| `spa_window_owner` | no | Owns `spa.window_transition()` and `spa.window_admit()` | Reads the window state; changes it only through the transition function |

Memberships between roles are PostgreSQL 16 `SET`-only grants (`INHERIT FALSE`,
`ADMIN FALSE`): the migrator may become the function owner to hand over a function, and
the worker may become the agent role, but neither gains the other's privileges by
default or can grant them on.

```mermaid
flowchart LR
  subgraph Logins
    APP[spa_app]
    WRK[spa_worker]
    DSP[spa_dispatcher]
    MIG[spa_migrator]
  end
  subgraph "Tenant tables (forced RLS)"
    ID[engagement<br/>membership_subject<br/>membership]
    OB[outbox<br/>processed_event<br/>poison_obligation]
    AU[audit_event]
    SE[user_session<br/>step_up_challenge]
  end
  T[(tenant<br/>shared)]
  F{{auth.my_memberships<br/>SECURITY DEFINER}}
  LK{{auth.lock_my_membership<br/>SECURITY DEFINER}}
  APP -- "read, selected tenant only" --> ID
  WRK -- "read, selected tenant only" --> ID
  APP -- "append" --> AU
  WRK -- "append" --> AU
  APP -- "insert envelope" --> OB
  WRK -- "insert, read" --> OB
  DSP -. "metadata columns,<br/>every tenant" .-> OB
  APP -- "insert, touch" --> SE
  APP --> F
  WRK --> F
  APP --> LK
  LK -- "lock FOR SHARE,<br/>selected tenant" --> ID
  F -- "token subject's<br/>active rows only" --> ID
  APP & WRK & DSP -- "id, status" --> T
  MIG -- "owns; still bound by RLS" --> ID
```

## The tenant table template

Every tenant table has:

- `tenant_id uuid NOT NULL REFERENCES tenant (id)`, and a `(tenant_id, id)` key;
- **every foreign key to another tenant table includes `tenant_id`**, so a row can never
  point into another tenant;
- row-level security **enabled and forced**, so the owner is bound too;
- one permissive policy for the tenant roles (never `PUBLIC`):

  ```sql
  USING      (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
  WITH CHECK (tenant_id = NULLIF(current_setting('app.tenant_id', true), '')::uuid)
  ```

An unset or empty tenant compares as `NULL`: no row is visible and no write passes the
check. Any restriction beyond tenancy (screening permission, auditor engagement) is a
**restrictive** policy, which PostgreSQL ANDs with the tenant policy rather than ORing.
The template lives in `spa.db.rls` so every migration writes the same SQL.

**Classified tables (template ready, tables planned):** a `restricted_class` column that
is `NOT NULL`, has no default and allows only `STANDARD` or `SCREENING`; a restrictive
policy hiding `SCREENING` rows without the screening permission. Only approved
**roots** set their own class (a case, and a screening result, which may exist before
any case). Every other classified table is a **dependent**: a composite foreign key
carries `(tenant_id, parent, restricted_class)` from its parent, so it can't be weaker
than the parent. The conformance checks refuse a dependent registered without that key.

**Auditor scope (template ready):** a restrictive policy lets members and service work
through, and an auditor only with a complete engagement whose period covers the row and
whose record classes include it. An unset or unknown mode sees nothing.

## Transaction context

Policies read transaction-local settings (`app.tenant_id`, `app.auth_mode`,
`app.perm_screening`, the engagement settings, `app.auth_oid`, `app.auth_tid`).
`spa.db.context.apply` is the only writer:

- it runs only inside a transaction, with bound parameters and a fixed list of keys;
- every call writes **every** key, blanking the ones it doesn't use;
- settings are `is_local`, so they end with the transaction whatever its outcome;
- the pooled engine is configured to roll back every returned connection; SQLAlchemy
  discards a connection whose reset fails rather than reusing it.

Tests check, on the same physical connection, that nothing survives a commit, a rollback
or a cancelled statement. After a task is cancelled mid-query and after a connection is
invalidated, the next checkout (a replacement connection, for the invalidated one) has
no settings and sees no tenant rows.

## Membership bootstrap

A user's tenant isn't known before their memberships are read, but `membership` is
itself tenant-scoped. `auth.my_memberships()` bridges that:

- it takes **no arguments**: the subject comes only from `app.auth_oid` and
  `app.auth_tid`, which trusted code sets from the validated token;
- it's `SECURITY DEFINER`, owned by the `NOLOGIN` role `spa_auth_owner`, with a pinned
  `search_path` and schema-qualified references;
- revoked rows are filtered before anything is returned, and it returns only
  `tenant_id`, `role` and `engagement_id`;
- the owner's own policy matches both the oid and the directory, so selecting a tenant
  can't widen what it sees;
- only `spa_app` and `spa_worker` may execute it.

## Sessions, step-up challenges and the membership lock

How these are used is in the [security model](security-model.md).

- `user_session`: one row per tenant, directory, subject and sign-in session (`sid`),
  with `last_seen_at` and `fresh_auth_at`. `spa_app` can insert it and update only those
  two times; no role can delete it, so an expired row keeps the latest verified sign-in
  as a high-water mark.
- `step_up_challenge`: the same key, a 32-byte nonce hash, issue and expiry times (expiry
  at most five minutes after issue, enforced by a `CHECK`) and a consumed time.
- `auth.lock_my_membership()`: like the bootstrap function it takes no arguments and is
  `SECURITY DEFINER` under `spa_auth_owner` with a pinned `search_path`, but it also binds
  the selected tenant, and it locks the rows `FOR SHARE` in the caller's transaction.
  `FOR SHARE` needs an `UPDATE` privilege, so the owner holds `UPDATE (revoked_at)` under
  a policy whose `WITH CHECK (false)` refuses every actual update; `spa_app` has no
  `UPDATE` on `membership` at all. Only `spa_app` and `spa_worker` may execute it; the
  worker uses it to recheck the person a task acts for.

**Engagement record classes** are limited to `payment`, `supplier`, `flag`, `case`,
`invoice`, `decision` and `evidence` by a `CHECK` (non-empty, no nulls, a subset of
that list). The migration that added it fails if an existing engagement holds any other
class, rather than accepting it.

## Outbox metadata

`outbox` holds the task envelope only: id, tenant, event type, dedup key, the trusted
subject and actor references (a human actor as oid plus directory, the same identity a
membership uses), status, lease, counters and replay generation. Business
payloads stay in tenant tables under normal RLS. `processed_event` must match its outbox
row's own dedup key; `poison_obligation` is keyed by `(outbox_id, replay_count)` and
deliberately not tied to the outbox's current replay count.

The dispatcher reads only the metadata columns, in every tenant, and may update only
`status`, `publish_count`, `last_published_at` and its own attempt time (and a poison
obligation's publication and attempt times). It can't read
the subject, actor, outcome or replay-lineage columns, change a lease, counter or key,
insert, delete or truncate, or touch any other table. It reads `processed_event`'s
tenant beside its dedup key, so finished work in one tenant never hides another
tenant's work with the same key.

## Outbox lifecycle

```mermaid
stateDiagram-v2
  [*] --> PENDING: use case commits the row
  PENDING --> PUBLISHED: dispatcher confirms a send
  PENDING --> DONE: effect + processed_event, or a safe refusal
  PUBLISHED --> DONE: effect + processed_event, or a safe refusal
  PENDING --> DEAD: fifth recorded failure (+ poison obligation)
  PUBLISHED --> DEAD: fifth recorded failure (+ poison obligation)
  DEAD --> POISONED: obligation published
  DEAD --> PENDING: admin replay (new generation)
  POISONED --> PENDING: admin replay (new generation)
```

- **Leases are fenced.** A worker takes a row with one compare-and-set that bumps
  `lease_gen` and sets a 5-minute `lease_until`. Every later write (renewal, failure,
  the final effect) repeats the owner, generation, replay generation and a live
  lease, so a worker that lost its lease writes nothing. At `lease_until` the lease
  may be taken over.
- **One effect per dedup key.** The final transaction locks the person's membership,
  then the business rows the handler will write (a lock-only step), then the outbox
  row, which proves the lease is still held. Only then does the handler write, and the
  effect, `processed_event` and `DONE` commit together. A safe refusal takes the same
  locks in the same order.
- **Failures are counted, deliveries aren't.** A recorded failure clears the lease;
  the fifth makes the row `DEAD` and inserts its `(outbox_id, replay_count)` poison
  obligation in the same transaction. Only a failure the handler reports on purpose
  counts, and only once its rollback is known to have finished. Any other error (a lock
  or statement timeout, a lost connection, a failed lease renewal, an unknown commit
  outcome) is retried without counting and without acknowledging the message. If a crash left a
  row at five failures without `DEAD`, the next delivery finishes it, and acknowledges
  the message only once that has committed.
- **Publication makes progress.** Just before each send, the dispatcher re-checks
  that the row is still eligible and unchanged since it was read, and records the
  attempt time. A row whose send failed is due again 11 minutes later, behind rows not
  yet tried, so failing rows can't hold the head of the queue from one run to the
  next. Poison obligations are paged and retried the same way. Three failed sends in a
  row stop the run as a queue outage.
- **Lock order.** Membership, then business rows, then the outbox row; a poison
  obligation only after its outbox row, whether a failure, a replay, poison marking or
  retention touches it.
- **Terminal age.** `terminal_at` is set on `DONE` and `DEAD`, kept through
  `POISONED` and cleared by a replay; `CHECK`s keep it consistent with the status and
  keep terminal rows unleased. A replay records the admin as oid **and** directory
  (`replayed_by`, `replayed_by_tid`, paired by a `CHECK`).
- **Retention.** A worker-identity job prunes one tenant at a time: obligations 30
  days after publication, then rows 45 days after `terminal_at` that have no
  obligation left, with their `processed_event`. An unpublished obligation is never
  pruned, and the foreign key from obligation to row backs that up. Rows another
  transaction holds (a replay, a failure, a poison marker) are skipped until the next
  run. The migration that adds `terminal_at` refuses to run over existing terminal
  rows rather than guess their age.

## From a council file to a decision

```mermaid
flowchart LR
  F["Council file<br/>(monthly CSV)"] -->|"conditional fetch,<br/>SHA-256 manifest"| S["Private staging<br/>readable up to 168 h"]
  S --> N["Normalize<br/>one payment or one<br/>coded rejection per record"]
  N --> R["Resolve suppliers<br/>frozen, versioned<br/>name rule"]
  R --> D["Detect duplicates<br/>up to 11 months read,<br/>rule dup/1"]
  D --> E[("Sealed run evidence<br/>immutable")]
  S -.->|"once verified,<br/>or at 168 h"| P["Retention prune<br/>bounded batches"]
  E --> C["Review cases<br/>potential exposure,<br/>decided by people"]
```

1. **Ingest.** An operator imports one council month. The file's bytes, hash, licence and
   the publisher's own coverage statement are recorded on a manifest; a repeat download
   with the same bytes is recognised and stages nothing. Staged rows can be read for at
   most 168 hours; a retention job deletes them in bounded batches, earlier once the
   version's normalization is verified.
2. **Normalize.** Every staged record becomes exactly one payment (exact GBP, credits and
   redacted names kept as published) or one coded rejection. The database checks the
   counts in the same transaction, so a version is never half-normalized.
3. **Resolve suppliers.** Payments are grouped into tenant-local suppliers by a frozen
   name rule: case, punctuation, diacritics and legal-form spellings are unified, legal
   forms themselves are kept apart. The rule is fingerprinted, and a job running any
   other rule writes nothing.
4. **Detect duplicates.** Each month's payments are compared with every month that could
   hold an earlier copy or a credit, by payment date rather than by file. Pairs are
   same-supplier or near-alias matches inside a frozen rule. A credit suppresses only the
   pairs whose later payment it matches, and only when that match is unique both ways and
   every month that could hold a competitor has been read. Candidates are leads for
   review, never findings.
5. **Review cases.** Pairs that share payments become one case per underlying duplicate,
   kept apart for one supplier and for near-alias suppliers. A case's *potential*
   exposure is every copy beyond the original, less the copies a matched credit cancels,
   in exact decimal; it is never a confirmed loss. A case can be decided only when every
   month its payments depend on has been read. An analyst records the decision through
   the API on the version they saw, with a fresh sign-in, and the database refuses any
   decision that doesn't move its case exactly once. A decided case never changes: new
   evidence opens a linked case.

## Ingestion and raw staging

Three tenant tables under the same template, reachable by `spa_worker` alone (no API,
dispatcher or scanner access, and so no auditor access):

| Table | Holds | Key rules |
| --- | --- | --- |
| `import_run` | Every attempt to import one source month, what it observed (URL, HTTP status, ETag, Last-Modified, SHA-256) and how it ended: `STAGED_NEW_VERSION`, `SAME_VERSION`, `NOT_MODIFIED` or `FAILED` with a reason code | A run owns its month until its deadline (10 minutes, database time); only after that may another run mark it `abandoned`. A finished run can't be changed (trigger). Each success gets the month's next `observation_seq` (below) |
| `source_manifest` | One row per distinct version of a file: provenance (the listed URL and the URL that answered), licence, fingerprints, counts, staging state | Unique per tenant, source, period and SHA-256 (the same bytes are one version) and per version number. Provenance columns can't be updated. `raw_delete_by` is exactly 168 hours after the database-set `staged_at`. Status only moves forward: `STAGED` → `VERIFIED` → `RAW_DELETED`, or `STAGED` → `RAW_DELETED` as expired. Each state carries exactly its own evidence (below) |
| `raw_row` | Each record exactly as published, as a text array in header order, with its logical record number and starting line | Composite foreign key to its manifest; a flat array of at most 64 fields, none NULL or longer than 2,000 characters. Rows can be added only while the version's own staging run is running (trigger) |

```mermaid
flowchart LR
  F[Fetch and parse<br/>no transaction] --> T
  subgraph T [One staging transaction]
    L[advisory lock:<br/>tenant, source, month] --> R[lock own run row; then check<br/>RUNNING, tenant ACTIVE,<br/>deadline by the clock now]
    R --> H{same SHA-256<br/>already a version?}
    H -- yes --> S[run: SAME_VERSION]
    H -- no --> N[manifest + every record<br/>+ audit row]
    N --> V[run: STAGED_NEW_VERSION]
  end
```

- **All or nothing.** The manifest, every record, the audit row and the run's outcome
  commit together; a failure in any insert batch rolls back the whole month. A failure is
  recorded on the run only after the rollback is known; if the commit's outcome is
  unknown, the run is re-read and otherwise left for the next run to settle. A `304`
  finishes its run in the same kind of transaction, under the same checks.
- **Deadlines by the clock, after the locks.** `now()` is fixed when a transaction
  starts, and a lock wait can carry it past a deadline, so run and staging deadlines
  are checked with `clock_timestamp()` once the locks are held, and again in the
  statement that finishes the run. The tenant's status is rechecked after the locks;
  without a lock on the tenant row that narrows a concurrent suspension, it doesn't
  exclude it.
- **Reading staged rows** goes through one store method that locks the manifest first,
  then refuses unless it is `STAGED` and before its deadline by the clock. It returns
  every row or none: a missing row, or a deadline that passes during the read, refuses.
  Expired rows are unreadable even if deletion is late.
- **Each state carries its own evidence.** `STAGED` has no verification; `VERIFIED`
  needs a verification time inside the staging window and normalized plus rejected
  counts that add up to the rows staged, and that evidence can't change afterwards. A
  version can't be verified after its deadline. `RAW_DELETED` needs no rows left, a
  deletion count equal to the rows staged and a time after verification
  (`VERIFIED_DELETED`) or at or after the deadline (`EXPIRED_UNVERIFIED`). The database
  checks the evidence is consistent; it can't prove normalization happened, which
  normalization's own reconciliation does.
- **Retention** (`python -m spa.jobs prune`) deletes a manifest's rows once they are
  verified or past their deadline, at most 5,000 per transaction and 200 transactions
  per run, locking the manifest first. The transaction that finds none left marks the
  manifest `RAW_DELETED` with its disposition and writes one `source.staging_deleted`
  audit row. A manifest that fails (another transaction holding it past the 2-second
  lock timeout, say) is skipped and retried on the next run; the run carries on with the
  others and exits non-zero. Manifests past their deadline that still hold rows are
  logged as `ingest.staging_overdue` and also make the run exit non-zero. The outbox and
  staging steps of `prune` run independently: one failing never stops the other.
- **Within the worker's own code.** These rules hold for the worker's store, and the
  constraints and triggers hold for any statement. The worker login still has direct
  table grants, so this isn't isolation from a compromised worker process.

## Payments and normalization

Each staged version is normalized once, in its own transaction after staging: every
staged record becomes exactly one **payment** or one **rejection**, and the version moves
to `VERIFIED` in the same commit.

| Table or view | Holds | Key rules |
| --- | --- | --- |
| `payment` | One accepted record in the common schema: supplier name and status (`NAMED`, `BLANK` or `REDACTED`), Decimal amount, amount basis, payment date, expense type, reference, plus the record and line it came from | Composite foreign key to its version, by tenant, id, source and month. A name only when `NAMED`. The auditor-scoped record class `payment`: forced RLS, the tenant policy and the restrictive engagement policy on `payment_date` |
| `payment_rejection` | A record that isn't a payment: its record and line, one code (and field) and a provenance fingerprint | Closed code and field pairs, which must hold as true: a code that names a field can't leave it empty. The fingerprint is SHA-256 over tenant, source, month, file hash and record number: which record it was, not what it said. Worker only |
| `normalized_version` | One row per version whose outcomes were written, added by the outcome tables' own insert guard | Its deferred check makes outcomes commit only together with their version's `VERIFIED` |
| `month_current_version` (view) | Each month's current version and its state | The version of the latest successful observation: `CURRENT` once verified, `PENDING` while staged, `UNAVAILABLE` if it expired unverified. Never an older version instead |
| `current_payment`, `payment_500` (views) | The current version's payments; those of £500 or more either way | `security_invoker`, so the reader's own row-level security applies. Worker only for now |

- **The database proves the outcomes.** Payments and rejections can be written only
  while their version is `STAGED` and before its deadline. Moving it to `VERIFIED`
  checks, in the same transaction, that the staged records are exactly 1 to N and that
  every staged record and line has exactly one outcome: one grouped pass in which a
  staged record counts +1 and an outcome −1, so a missing, extra, doubled or misplaced
  outcome is refused even when the counts add up. The normalizer version is part of the
  verification evidence. Outcomes can't be updated, deleted or truncated.
- **One writer per version at a time.** Writing outcomes locks the version's row until
  commit. A second transaction writing outcomes for the same version waits for the first
  to finish and, once it has verified, is refused, so a verification never runs beside
  another transaction's uncommitted outcomes.
- **One transaction, parent first.** The month's advisory lock (the same key as
  ingestion), then the version's row, then its staged rows in batches. The deadline is
  checked by the clock after the locks, after the read, before each write and in the
  statement that verifies. Classification runs in a worker thread, overlapping the
  previous batch's writes. A lost commit is settled by re-reading the version under the
  same locks: verified (or verified and since deleted) is a success.
- **Which version is current.** A successful import run takes the month's next
  `observation_seq` while it holds the month's lock, so the order is the order runs
  actually finished in, not a timestamp. The same order picks the validator for the next
  conditional request. A file that reverts to earlier bytes makes that earlier version
  current again.
- **The £500 view is sign-aware and incomplete across councils.** It holds current
  payments of £500 or more either way, so a large credit counts. Councils publish
  differently (see [data sources](data-sources.md)), so it isn't a like-for-like
  comparison.
- **Within the worker's own code**, as for ingestion: the worker login has direct table
  grants, so these rules protect the worker's own path, not against a compromised
  worker.

## Suppliers

Supplier resolution groups a verified version's named payments into **suppliers**. A
supplier is a provisional name grouping within one tenant, not a verified legal entity:
two companies can share a name. Blank and redacted payments are never resolved.

**The name rule, `name-norm/1`.** Each published spelling gets a key that unifies only
differences that don't change a name:
- case and spacing;
- punctuation and a fixed set of apostrophes;
- Latin diacritics;
- `&` against "and";
- legal-form spellings, so "Limited", "Ltd" and "L.T.D." match.

Everything else stays apart, including the legal form itself, so "Acme Ltd" and
"Acme LLP" are two suppliers. A name with any non-Latin letter is kept exact, with only
its spacing collapsed, because removing marks can change a word in other scripts. A
name with no letter or digit, or a key too long to index, gets no key and is excluded
with that reason.

The rule is frozen by a fingerprint of its steps, its lists and the Unicode version.
Nothing is written unless the running rule matches. Any change is a new rule version,
never an edit.

| Table or view | Holds | Key rules |
| --- | --- | --- |
| `supplier_key` | One normalized key per tenant and rule version | Its primary key is its only index. It commits only with an alias that uses it and, unless excluded, with its supplier (a deferred check) |
| `supplier` | One supplier per key: a random id and the key it came from | Unique per key. An excluded key can't have one |
| `supplier_alias` | Each exact published spelling, with its key (or why it has none), how it was resolved (`NEW_KEY`, `JOINED_KEY` or `NO_KEY`), and the first payment seen with it | That payment must exist, be `NAMED`, belong to the same tenant and carry exactly this spelling |
| `supplier_resolution` | One completion record per resolved version: rule version and fingerprint, and its counts | Insertable only for a verified version, and only with the frozen rule's exact fingerprint. Every named payment must have an alias, and every count is recomputed by the database and must match |
| `payment_supplier` (view) | Each current payment with its resolution state (`RESOLVED`, `EXCLUDED`, `PENDING` or `NOT_APPLICABLE`) and supplier | A supplier appears only once its version's completion record exists. Until then a named payment is `PENDING` |
| `month_supplier_coverage` (view) | Each month's current version and whether it's resolved | A month that's pending, unavailable or unresolved is a gap, never "no match" |

- **Immutable and tenant-scoped.** Every supplier row is insert-only: updates, deletes
  and truncation are refused, even for the owner. Each table has forced RLS and the
  tenant policy. Only the worker writes them, and the views are `security_invoker`.
  The API reads only the columns that join a published spelling to its supplier
  (column grants), to show a member's company.
- **Short transactions, then publication.** Payments aren't changed. A version's keys,
  suppliers and aliases are written in chunks of 5,000 spellings, each its own
  transaction. Each chunk is idempotent, so a crash between chunks leaves only correct
  partial work. A final transaction writes the completion record and its audit row.
  Resolving a published version again writes nothing (`ALREADY_RESOLVED`), once its
  completion record is read back with the running rule's fingerprint. A commit whose
  outcome is lost, or a completion another run published first, is reconciled once
  against the record this run would have written; anything less stops for an explicit
  retry.
- **Built for stale statistics.** The completion recount runs as grouped passes with no
  join, and each key table's primary key is its only index. Tests check, as the worker
  with custom and generic plans, that key lookups probe the full key and the recount
  reads each row once while the planner thinks the tables are empty, and the view looks
  up each supplier table on its full key. That is tested behaviour on PostgreSQL 16, not
  a planner guarantee. **Statistics recording no live rows on nonzero pages** (a table
  analyzed after its rows were deleted or rolled back, or while another transaction's
  insert was uncommitted) can still make a chunk's lookups of its payments
  scan the tenant ([timings](evidence/resolve-leeds-2026-08-09.md#synthetic-timings-at-the-record-cap)),
  so each chunk and the completion check for that state first and refuse with
  `MAINTENANCE_REQUIRED`: the chunk writes nothing, earlier chunks stay, and the version
  stays `PENDING` until `maintain --stage resolve` and an explicit rerun.
- **Supplier keys are deterministic.** The same spelling always gives the same key under
  a fingerprinted rule, a fast path for plain-ASCII names is tested to give exactly the
  general path's keys, and every completion is checked against a recount taken straight
  from the payments.
- **Read one version at a time.** Readers of `payment_supplier` name the tenant and one
  current version (`WHERE tenant_id = … AND manifest_id = …`), and take coverage from
  `month_supplier_coverage`. At 100,000 payments that read takes 0.25–1.4 s locally,
  depending on how many distinct names the version has
  ([timings](evidence/resolve-leeds-2026-08-09.md#synthetic-timings-at-the-record-cap)).
  A single statement over a tenant's whole history doesn't fit the 2-second statement
  limit at that volume. Per-version reads don't limit detection to one month: a
  cross-month comparison combines pinned versions. The view's comment states the same
  rule. The database doesn't enforce it: each reader's code review and tests check it.
- **Migration:** `0005` to `0006` and back gives the identical catalog. A downgrade is
  refused if any supplier row exists.
- **Within the worker's own code**, as for payments: these rules protect the worker's
  path, not against a compromised worker.

## Supplier identity

A supplier is a name grouping, not a company. Linking it to a Companies House company is
a separate, on-demand step (`python -m spa.screening company ...`), and the link is
evidence a person can read and reverse, never a change to the grouping.

| Table | Holds | Guarded by |
| --- | --- | --- |
| `company_check` | One record per Companies House read for a supplier: a search (the query, every candidate scored by the frozen `screen-name/1` rule, whether it read every result) or a profile (number, name, raw status, incorporation and dissolution dates, previous names), with its outcome and the SHA-256 of the response | Only a found profile carries company facts, and only an answered read carries a digest; a failure (`NO_KEY`, `CH_UNAVAILABLE`, `CH_RATE_LIMITED`, or `CH_INCOMPLETE` at the per-supplier cap) is recorded too. Classification fixed to `STANDARD`, with the screening policy |
| `supplier_company` | Each supplier's link history as numbered versions: `LINK` (number, method `AUTO_EXACT_CURRENT` or `OPERATOR_CONFIRMED`, and the profile check it rests on) or `UNLINK` | Versions run 1, 2, … with no gap (a self-reference to the previous one). A link cites a found profile of the same tenant, supplier and number. An unlink follows a link. An automatic link is only ever version 1, so a supplier a person has unlinked is never re-linked automatically. Classification fixed to `STANDARD` |

- **Applicability by legal form.** Identity applies only to a supplier whose name ends
  in a company legal form (Ltd, PLC, LLP and their long forms); anyone else is
  `NOT_APPLICABLE`, never searched or verified, never pending, even if linked.
- **Automatic links are narrow.** Exactly one active company whose current name equals
  the supplier's after normalization among the results returned, no other exact name
  with an unknown status, confirmed by a profile read of that same number. A search
  that stopped at five pages still qualifies, and its stop stays in the evidence; an
  exact company on an unread page can't be seen. Everything else waits for a person to
  confirm a number at a prompt.
- **Re-checks.** A failed or empty read of the linked number leaves the link in place
  but the identity not screened, with its reason, until a later read succeeds. A
  confirmed profile with changed facts becomes a new link version, so the dated view
  follows it; the same facts write nothing. Reads of other numbers never displace it.
- **Status on a payment date** comes only from the linked profile's incorporation and
  dissolution dates: before incorporation, existed, after dissolution, or unknown when
  a date is missing or the dates disagree. The current status is shown apart.
- **Immutable and tenant-scoped**, as for suppliers: insert-only, forced RLS and the
  tenant policy. The worker writes; the API only reads. Migration `0017` is refused
  on downgrade if any row exists.
- **Request limits** are settings: 550 requests per 300 s, 250 per supplier, at most
  five pages of 100 per search, no retry. After a 429 nothing more is sent in that run.
  An incomplete or failed read leaves the supplier pending with its reason, never "no
  company".

## Sanctions screening

The UK Sanctions List is reference data shared by every tenant, so its tables have no
tenant column; what a tenant's suppliers matched is the tenant's own restricted data.

| Table | Holds | Guarded by |
| --- | --- | --- |
| `sanction_list` | One version per distinct file: its SHA-256, DateGenerated, how it was validated (the published schema's path and SHA-256, or fields only) and its counts | Shared, insert-only; read by the app and the worker |
| `sanction_entry` | Each designation of a version: Unique ID, kind (individual, entity, ship), regime, date designated, every name and alias, registration numbers, postcodes, birth months, nationalities | Shared, insert-only, keyed by version and Unique ID |
| `sanction_load` | Every load attempt, numbered 1, 2, … with no gap: `SUCCEEDED` with the version it activated, or `FAILED` with its reason (`NOT_XML`, `DOCTYPE`, `SCHEMA`, `FIELDS`) | Shared, insert-only. The latest attempt alone decides the active list |
| `screening_run` | One run for a tenant: the attempt and version it used (none when no list is active), the rule, and counts by result | Tenant-scoped, insert-only, classification fixed to `SCREENING` |
| `screening_result` | Each supplier's result in a run, with the direct, identity and related check states and reasons, and the linked company its related check read | As above. A hit count goes with `STRONG` or `POSSIBLE`; `NO_MATCH` needs every applicable check complete |
| `screening_case` | One case per supplier, subject (the supplier, or one of its officers or PSCs) and listed entry: status (`OPEN`, `CONFIRMED`, `FALSE_POSITIVE`), version and current hit | As above; never deleted. A moved head raises the version by one and reopens the case; a status changes only to the decision recorded for its version |
| `screening_hit` | Each hit's evidence: both names, the score, which identifiers agreed and their compared values, the result, a related subject's role, natures of control and appointed or notified date, and a digest of that evidence | As above, insert-only; at most one hit per case in a run |
| `screening_decision` | A compliance reviewer's Confirmed or False positive, with a comment (up to 2,000 characters), on one case version and its head hit: the reviewer's pseudonym and role, when, and the request's idempotency key and digest | As above, insert-only, written by the app; one per case version. It is the decision's only record: no audit event |

- **Activation never rolls back.** The active list is the latest attempt's version if
  it succeeded, otherwise none (`NO_ACTIVE_LIST`, `LIST_INVALID`). A file not newer than
  the last version is refused without an attempt, except that version's own file,
  which is validated again and reactivated. The active file again is a no-op only when
  it validates; failing, it is a failed attempt. Loads take a lock and a concurrent one
  is refused. A run publishes only if no load was recorded after it read the list,
  checked under that lock held shared; otherwise it writes nothing.
- **Results.** `STRONG` is a name scoring 85 or more under `screen-name/2` (a
  single-word name is compared whole) with an agreeing identifier: for a company (the
  supplier) a listed entity's company number or registered-office postcode, for a
  corporate officer or PSC its registration number only,
  for a person (an individual officer or PSC) a listed individual's birth month or
  nationality. `POSSIBLE` is the name alone, and a listed ship is always `POSSIBLE`. A
  non-company supplier's old link corroborates nothing, and its officers and PSCs are
  never read. A check that couldn't run, or read only part of a register, makes a
  hit-free result `NOT_SCREENED`; only personal details that agreed are stored.
- **Cases keep their evidence.** Each run's hit on the same entry joins the case when
  its evidence digest differs from the head's (a new link, another agreeing number, a
  better alias, a changed entry), or when a newer list gives the same evidence; only a changed digest moves
  the head and version and reopens the case. A replay adds nothing. Runs and loads are numbered, never rewritten. Migrations `0018`
  and `0019` are refused on downgrade if any row exists.
- **Review.** The app reads these tables only for a compliance reviewer, whose
  transaction holds the screening permission; any other role, or another tenant, sees
  no row and no count. Payments since a designation stay a worker read (the CLI's
  single-supplier `screen`): the app reaches payments only through the base table.

## Procedure rules

Payment procedure rulebooks are reference data shared by every tenant, so their tables
have no tenant column ([ADR 0005](adr/0005-postgresql-hybrid-retrieval.md)). A rule
reaches a tenant's payment only through the agent's view of that tenant's pinned case.

| Table | Holds | Guarded by |
| --- | --- | --- |
| `rulebook` | One rulebook: publisher, title, the payment source it governs, its class (`PUBLISHED` or `SYNTHETIC`), licence and attribution | Shared, insert-only, written by the worker. Published means the Open Government Licence with an `https` licence page; synthetic means a `(fictional)` publisher and no licence page |
| `rule_version` | Each dated version: its label, the day it takes effect and the SHA-256 of the file it was loaded from | As above. Two versions never take effect on the same day; a version ends when the next begins |
| `rule_clause` | Each clause of a version: id, order, heading, text, its SHA-256, page, and a full-text vector (heading weight A, text weight B) | As above, with a GIN index on the vector |
| `rule_clause_embedding` | One embedding per clause and model | As above. A `real[]` of exactly 1,024 numbers, none null, with a finite, non-zero norm |
| `rule_query_embedding` | One embedding per fixed query text (topic or benchmark question) and model, keyed by the text's SHA-256 | As above |
| `agent_rule` (barrier view) | For the pinned case's payments: the clauses of the rulebook for each payment's own source and class, in the version in force on its payment date, with that version's end date | Owned by the view owner and read only by the agent role; the class comes from `case_payment` |
| `agent_rule_query` (barrier view) | The stored query embeddings a hybrid lookup compares with | As above; shared data, no class |

- **One ranking.** The agent's lookup and the benchmark run the same statement over rows
  that already passed eligibility: full-text rank for keyword, fused with exact cosine
  similarity by reciprocal rank fusion for hybrid. The method is a setting
  (`SPA_AGENT_RETRIEVAL`, keyword by default).
- **Loading.** `python -m spa.rules load` inserts each corpus file once. A version
  already loaded from a different file is refused, never changed. Migration `0021` also
  lets `evidence_registration` record `clause` evidence, and is refused on downgrade if
  any rule row exists.

## Duplicate candidates

Detection pairs payments that may be duplicates. A candidate is a lead for review, never
a finding. Each run covers one **target version**: one tenant, source, month and current
manifest. It records the pairs whose **later** payment belongs to that version, so every
pair has exactly one owner.

**The rule, `dup/1`.** Each rule pairs a payment with its nearest earlier match, in the
order payment date, month, record number, payment id. An identical pair found by two
rules is recorded once, under the first:

| Rule | Pairs | Window |
| --- | --- | --- |
| `SAME_SUPPLIER_REFERENCE` | Same supplier and amount, equal reference | 92 days |
| `SAME_SUPPLIER_NEAR_REFERENCE` | Same supplier and amount, references that differ only in formatting (case, spacing, punctuation, symbols, control and format characters) or by one swap of two adjacent characters, neither a digit | 92 days |
| `SAME_SUPPLIER_WINDOW` | Same supplier and amount, **£500.00 or more** | 14 days |
| `NEAR_ALIAS_WINDOW` | Different suppliers whose name keys are one edit apart, same amount | 14 days |

- **References.** Each source declares what its reference means. Leeds publishes a
  per-line transaction number, so the two reference rules don't run on Leeds; its pairs
  say `LINE_ID`, or `MISSING` when a reference is absent. A source without a declared
  policy is refused.
- **Near aliases.** No digit may be part of the edit ("unit 1" against "unit 2"), keys
  need 8 characters after their branch prefix, and a change in a legal form ("ltd"
  against "llp") never counts. No supplier is merged: the rule only records a candidate.
- **The £500 scope.** `SAME_SUPPLIER_WINDOW` pairs under £500 aren't flagged. Each run
  counts them, with their gross later-copy amount; that is not an exposure figure, and
  it doesn't say those pairs aren't duplicates.
- **Severity** is a ranking only: `HIGH` for the reference rules, `MEDIUM` for near
  aliases and for same-supplier pairs of £5,000 or more whose references don't differ,
  otherwise `LOW`. Same-day timing and expense type are recorded on the pair but don't
  change its severity.

**Credits.** For every target payment, detection counts the credits that could reverse
it: same supplier, the exact negative amount, dated on the day or up to 31 days after.
A pair is suppressed (`SUPPRESSED_REVERSAL`) only when its later payment's credit is
`MATCHED`. That means:
- exactly one credit matches that payment, and that credit matches no other payment;
- every month that could hold a competitor was read and resolved.
A credit is therefore spent at most once. A contested, incomplete or ambiguous credit
never suppresses a pair: it is recorded as an evidence gap. Rows with no resolved
supplier are never matched.

**Calendar and scope.** Detection works on payment dates, not publication months. Leeds
dates a payment up to 92 days before the month that publishes it, and never after. A
run therefore reads every month that can hold a payment dated within 123 days of the
target month: at most 11 versions, derived from these bounds, not assumed. Each is read
one version at a time, with an explicit tenant and manifest, and its two reads must give
exactly the same payment ids. Months that are absent, pending, unavailable or unresolved
are gaps, listed on the run and marked on nearby pairs. Payments dated outside the bound
are kept and marked `UNALIGNED_DATE`.

| Table or view | Holds | Key rules |
| --- | --- | --- |
| `duplicate_run` | One run: target, rule fingerprint, source policy, snapshot and evidence digests, counts | Unique per target, rule and exact input snapshot. Only approved source policies can be stored |
| `duplicate_run_slot` | Every month of the run's scope with its state, version and supplier rule; absent months too | Exactly the derived scope, checked at publication |
| `duplicate_flag` | One pair: rule, both payments, versions and suppliers, amount, day gap, relations, the later payment's credit status, gap markers, severity | Every attribute the database can derive from the payments is checked on insert. A fixed `STANDARD` evidence class |
| `duplicate_reversal` | A target payment's credit evidence: status, strong and possible counts, the matched credit | A matched credit is unique per run and must be the same supplier and exact negative amount, inside the window |
| `duplicate_run_seal` | The publication: the evidence digest and counts | See below |
| `duplicate_current_run`, `duplicate_current_flag` (views) | The run whose whole snapshot equals the current state, and its pairs | No row once any month in scope changes: a stale run is never served |

- **Publication.** One transaction takes every month's period lock in order (the locks
  ingestion and normalization take), rechecks the snapshot, writes the run and its
  evidence, then inserts the seal. The seal is refused unless:
  - the months are exactly the scope and still current;
  - the snapshot digest, every stored count and the evidence digest recompute from the
    stored rows;
  - every pair's credit status agrees with its payment's credit row.
  The seal writes the run's one audit event. No run can commit without its seal, empty
  runs included, and nothing can be added to a sealed run, in the same transaction or
  any later one.
- **Stale statistics.** If a table the publication reads or probes has statistics that
  record no live rows on nonzero pages (`reltuples = 0` with pages left: analyzed while it
  held only dead rows, or while another transaction's insert was uncommitted), the
  foreign-key and guard checks
  on its pair rows can match the tenant alone and exceed the statement limit. The
  publication checks for that state after its locks and before its first row, and refuses
  with `MAINTENANCE_REQUIRED`: nothing is published, and the detection backlog stops.
  The owner's `python -m spa.db.maintain --stage detect` vacuums and analyzes the
  stage's tables, verifies each from its counters, and fails if one is still in that
  state (dead rows an open snapshot still sees can't be removed). Tests check the
  refusal, and that the same data then publishes exactly within the limits. Each stage's
  tables are listed in `spa.db.statistics` and checked against the schema's foreign keys
  and guards. This is a precondition of the supported one-job-at-a-time operation, read
  at each write, not a guarantee about plans; hosted and concurrent operation will be
  assessed separately.
- **What the database doesn't recompute.** Counts of things that aren't stored (pairs
  under £500, references too long to check for a swap, payments with no credit) come from
  detection. They're covered by the evidence digest and by an independent test oracle.
  The completeness of the pair set, and the choice of each nearest match, are proved the
  same way.
- **Re-detection.** Same inputs give the same run, and nothing is written twice. A new
  version anywhere in scope makes the run stale; it stays in the tables as history, and
  the target is detected again. Resolving a version re-detects the targets whose scope
  holds it.
- **Refusals** are distinct outcomes, never "no duplicates": not ready, unsupported
  source, scope exceeded, capacity exceeded, candidate overflow, stale pins, mismatch and
  unknown. Nothing is retried automatically.
- **Migration:** `0006` to `0007` and back gives the identical catalog. A downgrade is
  refused if any duplicate row exists.

### Stale planner statistics

- **Plans tested under stale statistics.** The write paths are executed with forced
  custom and generic plans while the planner believes the tables are empty, and must
  read a bounded number of rows per inserted row. The one state known to defeat that is
  refused before any write (see [limitations](../README.md#limitations-and-trade-offs)).
- **Stale statistics stop a job before it writes.** A table whose statistics record no
  live rows on nonzero pages looks empty to the planner, and a write's key checks can then
  scan the tenant instead of probing one row. That follows an ANALYZE while the table held
  only dead rows, or one that overlapped another transaction's uncommitted insert (both
  reproduced in tests). Every write transaction checks its tables for that state
  first and refuses with `MAINTENANCE_REQUIRED` (exit status 3): nothing in it is written,
  earlier committed work stays, and nothing incomplete becomes current. The table owner's
  `maintain` command (see [operations](operations.md#council-data)) clears the state and fails
  if it can't, for example while an open snapshot keeps the dead rows. This covers the
  supported one-job-at-a-time local operation; it isn't a guarantee about plans, and
  hosted or concurrent operation will be assessed separately
  ([details](#duplicate-candidates)).

## Review cases

Migration `0008`. Duplicate review cases, built from the current duplicate runs and
decided by people. Every case table is tenant-bearing with forced row-level security and
a restrictive policy that hides cases from anyone but members and services. The tables
that hold case data carry the `STANDARD` class from `review_case` by composite keys; the
build bookkeeping tables (`case_build*`, `case_revision_seal`) hold no case data and are
unclassified.

| Table | Holds | Mutability |
| --- | --- | --- |
| `case_build`, `case_build_target`, `case_build_batch_plan` | One build generation: every month it read and its fixed plan | insert-only |
| `review_case` | A case: key, family, status, version, head revision, lineage pointers | updated only through its guard |
| `case_revision`, `case_revision_seal` | What a revision states (amount, members, exposure, reasons, digest) and its recount | insert-only |
| `case_flag`, `case_payment` | The cited duplicate flags, and one line per member with its credit provenance | insert-only |
| `case_build_case`, `case_link`, `case_build_supersede`, `case_build_batch`, `case_build_seal` | What each build projected, linked and superseded; batch receipts; the seal | insert-only |
| `review_decision` | A person's decision on one version and revision, with its labelling provenance | insert-only |

- **Revisions are sealed in the transaction that writes them.** A revision can't commit
  without its seal, nothing joins a sealed revision, and the seal recounts the flags,
  lines, roles, gross amounts, credits and `exposure = (n − 1 − m) × amount` from the
  stored rows.
- **Evidence is cited, not copied.** A flag cites the duplicate flag with its class; a
  `MATCHED` credit cites the member's own run's reversal row by key; a status derived
  where detection stored no row is checked against that run having none.
- **Builds are fenced.** Only the newest open build of a tenant can write; a receipt
  recomputes its batch's rows against the plan; the seal checks every planned batch, the
  totals, one case per payment per family, and that every month read is still current.
- **Decisions bind to the case as it stands.** A decision cites the current build's row
  for the case's head revision at its locked version; at commit the case must point at
  that decision, one version later, at the status the code names. The worker can't
  insert decisions, and a decided case never changes.
- **Currency for the API** comes from one fixed function, `spa.case_evidence_state()`,
  owned by a no-login role with read-only, tenant-scoped access to the month, run and
  build tables; it returns nothing for any session but a member's or a service's.
- **Declared limits** (design assumptions, not measured capacity; beyond any of them a
  build is refused before it writes anything): 36 months, 20,000 flags, 2,000 flags in
  one case, 8 decided revisions per payment, 64 decided cases linked from one case, 20,000
  open cases and 100 batches per build; a batch writes at most 500 cases, 2,000 flags and
  10,000 rows; a build gets 4 minutes to compute and 6 minutes to publish. The case build
  hasn't been timed on real Leeds months.
- **Stale statistics.** As with detection: the build's start, each batch and the seal
  check their tables first and refuse with `MAINTENANCE_REQUIRED`. Refused at the
  start, nothing is written. Refused at a batch, earlier batches stay and the build stays
  unsealed; after `maintain --stage cases`, the build reports `BUILD_IN_PROGRESS` until
  its publication deadline passes, then the next generation completes it (tested).
- **Migration:** `0007` to `0008` and back gives the identical catalog, also over
  populated duplicate tables. A downgrade is refused if any case exists.
- **Provenance** (migration `0012`). Two fixed functions, `spa.case_provenance()` and
  `spa.evidence_provenance()`, owned by the currency reader, classify each payment from
  its pinned import record as `PUBLISHED` (a recognised open licence, today `OGL-UK-3.0`,
  stated at an https evidence page), `SYNTHETIC` or `UNKNOWN` (anything else, including an
  unrecognised licence at an https page; never published), and a case as `MIXED` when
  its payments differ. It is descriptive only: no rule, amount, severity, permission or
  decision reads it.
- **Organisation name** (migration `0011`). `tenant.display_name` is optional, trimmed
  and bounded; the API returns it from `/me` so the UI can name the signed-in
  organisation. The tenant is always the one chosen from the person's live membership;
  the name is never read from a data source and never decides access.

## Anomaly cases

Migration `0020`. Single-payment rule flags (`anom/1`), run by the worker over a pinned
detection and decided by people. Every table is tenant-bearing with forced row-level
security, like the case tables. The rules and planted results are on the
[evidence page](evidence/anomaly-rules.md).

| Table | Holds | Mutability |
| --- | --- | --- |
| `anomaly_run` | One run of one month: rule fingerprint, pinned duplicate run, the month slots it read, snapshot and company digests, company watermark and row count, counts by rule, verdict and gap reason | worker, insert-only |
| `anomaly_flag` | One flag: payment, rule, severity, every rule's outcome for the payment, credit status | worker, insert-only |
| `anomaly_case` | A case per payment: status, version, head run, digest, rules, severity, exposure, credit unresolved | updated only through its guard |
| `anomaly_decision` | A person's decision on one version, citing the head run and digest | app, insert-only |

- **Runs are pinned and rechecked.** In the write transaction the worker locks each month
  it read and checks that the snapshot, the latest sealed duplicate run, the company
  evidence and the cases are still the ones it computed from; any difference refuses the
  write.
- **Cases follow the evidence.** A new digest on an undecided case is a new version; a
  new digest on a decided case, or any flag on a superseded case, reopens it; an
  undecided case no longer flagged is superseded; unchanged evidence only moves the head
  run. A superseded case keeps the rules that flagged it, but shows no exposure or credit
  mark, since no rule flags the payment now.
- **Decisions bind to current evidence.** A decision must cite the case's head run and
  digest at its locked version, and the head run must be current.
- **Currency** comes from one fixed function, `spa.anomaly_evidence_state()`, owned by
  the same no-login reader as `spa.case_evidence_state()`. It returns each
  month's latest run as `CURRENT` or `STALE`, and each current month without a run as
  `MISSING`. A run is current only while its pinned duplicate run's own month slots still
  hold too: that run reads later months than the anomaly run does, where a credit can
  reverse a payment.
- **Company evidence is counted as well as timed.** Link and check rows are stamped
  when inserted, not when committed, so a run records the tenant's row count beside the
  latest time; a check that commits after the run moves the count and makes it stale.
- **Migration:** a downgrade is refused while any anomaly row exists.

## Window state and checkpoints

A hosted window has one state row, `spa.window_state`: `RESTORING`, `OPEN`, `CLOSING` or
`CLOSED`, the window's epoch (a UUID version 7, new for every window) and a sequence
number. It starts `CLOSED` with no epoch.

- **Transitions.** Runtime roles can only read the row. The start and close steps change
  it only through `spa.window_transition(seq, target, epoch)`, which only the migrator may
  run. It's a compare-and-set on the sequence number, along four forward edges (`CLOSED`
  to `RESTORING` to `OPEN` to `CLOSING` to `CLOSED`), under an exclusive
  transaction-scoped advisory lock. A restore needs an epoch newer than any before it; a
  re-run of an interrupted start resumes its own epoch and refuses any other. The
  migrator owns the schema, so it could also write the row directly; nothing does, and
  that operator trust is a stated limit.
- **Admission.** With `SPA_WINDOW_STATE=database`, every runtime transaction first calls
  `spa.window_admit()`, which takes the same lock shared and requires `OPEN`. The worker
  and dispatcher in startup mode are also admitted while `RESTORING`. A transition to
  `CLOSING` therefore waits for transactions already admitted, and admits none after it
  commits. In `CLOSING`, leased work stops at its next transaction and stays recorded for
  the next window; its lease runs out within its time to live. The API answers 503.
  Locally (`local-open`) nothing is asked.
- **Start and close steps** (`python -m spa.db.window`) each check what they can see. A
  restore begins only while every runtime login and the checkpoint role are fenced; a
  re-run in the same epoch resumes where it stopped, with the startup logins possibly
  enabled, and never restores again. `OPEN` needs exactly the worker and dispatcher able
  to log in; the API, scanner and checkpoint role fenced with no session left; and no
  membership left over from a restore. `CLOSED` needs every runtime login fenced, no
  runtime session and no live lease. The cut fences, terminates and proves zero sessions;
  `probe-login`, run as each identity, proves its reconnect is refused. The scanner is
  never unfenced.
- **Checkpoint** (`python -m spa.db.checkpoint`). `dump` runs as `spa_checkpoint`, only
  while the window is `CLOSED` in the epoch named. It dumps both schemas inside an exported
  snapshot, so the manifest's every-tenant row counts and catalog fingerprint match the
  archive exactly. No row-security option is passed, so a role that RLS would filter gets
  an error, never a partial archive. `restore` checks the archive hash and key
  fingerprints, then restores into an empty database; its provisioning never unfences a
  login and refuses while a runtime login can log in. The administrator holds `SET`
  (never `INHERIT`) on the actual owners only for the duration, given back over a fresh
  connection whatever happens; its own grants are left exactly as they were. If they
  can't be given back, the restore says so and the window can't open until an operator
  removes them. `verify`, as `spa_checkpoint` only, compares the schema head, exact
  counts, outbox state, forced RLS and the fingerprint (owners, grants, default
  privileges, policies, triggers, definitions).
- **Deletion proof** (`python -m spa.adapters.checkpoint_store`). Archive, manifest and
  proof are written create-only. The proof binds the archive and its manifest by
  canonical name, ETag, version, size and hash, with the window's resource inventory.
  It expires 35 days after the checkpoint was created, however late it was verified.
  Before any deletion it must be consistent and both blobs unchanged; anything else
  refuses.
- **Obligations** run on every restore, before access, and only while the window is
  `RESTORING` in that epoch. Due staged rows are disposed of as the prune job would,
  judged at restore time, so restoring an older checkpoint changes nothing about when
  they go. Any obligation file this code can't apply refuses the start. Leases are
  cleared by `reconcile`, under the same `RESTORING` and epoch check.
- **Qualification** (`python -m spa.db.qualify`), as the administrator, reports every
  drift before any runtime login, then prints the administrator's own memberships for
  approval. The checkpoint role's privileges are checked as effective (direct, through
  `PUBLIC` or on a column), and nothing in the application schemas may be granted to
  `PUBLIC`.

None of this has run on Azure yet: the Entra logins, the checkpoint role's
`BYPASSRLS`, whether `NOLOGIN` refuses an Entra principal, and TLS are proven on the
real server.

## Audit

`audit_event` is **logically append-only**:

- runtime roles can insert and read, never update, delete or truncate;
- the database sets `id` and `occurred_at`; callers can't supply them;
- fields are bounded identifiers and codes, never free text, names or raw payloads;
- row triggers refuse `UPDATE` and `DELETE`, and a statement trigger refuses
  `TRUNCATE`, even for the owner;
- deleting a tenant never cascades into its audit rows.

**Limitation:** a superuser, or a migration that drops the triggers, can still change
rows. This is append-only by privilege and trigger, not a tamper-proof ledger. Retention
and lawful erasure will go through a reviewed, restricted path, not row edits.

## Setup and migrations

1. `python -m spa.db.provision`, as the database administrator: creates the roles,
   memberships and the `spa` and `auth` schemas; removes `PUBLIC`'s `CONNECT` and
   `TEMP` on the database and its privileges on the `public` schema; makes functions
   the migrator creates non-executable by `PUBLIC` by default. Safe to rerun. An existing
   role with unsafe attributes or an unexpected membership is reported, never repaired or
   dropped. When the administrator signs in with Entra (hosted), every runtime login is
   created `NOLOGIN`, and one that can already log in is refused rather than switched
   off.
2. `python -m spa.db.migrate upgrade head`, as `spa_migrator`: a preflight check
   refuses any other login, a drifted role, an unexpected or unsafe role membership, a
   missing schema, an object with an unexpected owner, `CREATE` on `spa` or `auth` for
   any project role but the migrator, `CREATE` on `public` or `CREATE`/`TEMP` on the
   database for any project role (directly or through `PUBLIC`), default privileges that
   let `PUBLIC` execute the migrator's functions or grant `PUBLIC` anything, or any
   privilege granted `WITH GRANT OPTION`, then applies the migrations.

In the local compose stack these are one-shot services that run before the API on every
`docker compose up`, so an existing volume is handled the same way as a new one. Each
service receives only its own credentials; the API receives only `spa_app`'s.

## Conformance checks

A hand-written registry lists every relation and function with its expected policies,
table and column grants, foreign keys and ownership. The tests compare the live catalog
with it exactly:

- an unregistered table, or a registered one that's missing, fails;
- tenant tables need `tenant_id`, forced RLS, the tenant foreign key and composite keys;
- a permissive policy for `PUBLIC`, or any `PUBLIC` grant, fails;
- every relation has its registered owner, and no one but an owner holds a grant
  option;
- project roles have safe attributes and exactly the planned `SET`-only memberships;
- a classified table is an approved root, or a dependent with the class-carrying key to
  its registered parent;
- `SECURITY DEFINER` functions need a `NOLOGIN`, unprivileged owner, a pinned
  `search_path`, and exactly the registered `EXECUTE` grants;
- every view is registered as one, is `security_invoker` and has exactly its registered
  grants.

Each check is also run against a deliberately broken schema to prove it fires.

## Planned tables

Added by later increments, each with a registry entry and the same template:
documents, with the scanner's constrained functions.
