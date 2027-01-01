# Architecture overview

This is the public summary of the approved architecture. Sections are labelled
**implemented** or **planned**; the [README status table](../README.md#implementation-status) is the
current source of truth for what exists.

## Purpose and scope

Supplier Payment Assurance checks UK public-sector supplier payments at two points:

- **Recovery (after payment):** ingest published council spending files into private
  staging, normalize them into payments, resolve their suppliers and detect likely
  duplicate payments across months, and turn duplicates into review cases with a
  code-computed *potential* exposure that people decide (all implemented for Leeds);
  unmatched credits and anomalies become cases later.
- **Prevention (before payment, planned):** register a simulated invoice, check it against
  history, open invoices and screening, and hold it fail-closed until a different,
  authorized person releases or rejects it.

Out of scope: moving money, making legal or sanctions determinations, multi-agent
systems, agent memory across runs, and any claim of production certification.

- **In scope:** operator-triggered council imports of bounded history (a few months per
  council), source-specific adapters, provenance, normalization, rejection handling and
  idempotency; automated sanctions-list refresh with supplier re-screening; review cases
  decided by people; durable background processing, recovery and retention.
- **Possible later, not committed:** scheduled council imports, multi-year backfills,
  resumable imports of very large files, a CSV upload screen, more councils,
  record-level sanctions deltas, selective re-screening, faster or push-driven sanctions
  refresh, email/SMS/Teams notifications, automatic model retraining.
- **Also out of scope:** a general web-scraping or ETL platform, automatic schema
  discovery, a data lake or warehouse, a separate sanctions service, executing payments,
  and automatic adverse compliance decisions.

## Components

| Component | Responsibility | Status |
| --- | --- | --- |
| `spa.api` | FastAPI routes, request schemas, error mapping | Implemented: `/health`, `/ready`, sign-in, outbox recovery, review cases and decisions |
| `spa.app` | Use cases, authorization, ports | Implemented: readiness, sign-in, background work, ingestion, normalization, supplier resolution, duplicate detection, case build, case reads and decisions |
| `spa.db` | Engines, sessions, migrations, query modules | Implemented: migrations through `0012`, a store per use case, the readiness probe |
| `spa.main` | Composition root: the only module that wires adapters into the API | Implemented |
| `spa.domain` | Pure rules: money, dates, IDs, state machines, boundary records | Implemented: [domain contracts](domain-contracts.md) |
| `spa.adapters` | The only modules that import cloud SDKs and talk to outside services | Implemented: Entra token verifier, Storage Queue (tested on Azurite), Leeds spending catalogue and download |
| `spa.worker`, `spa.jobs` | Queue worker loop; job composition root (worker, dispatcher, retention, council ingestion, normalization, supplier resolution, duplicate detection, case build) | Implemented, run locally; investigation requests are its business task |
| `spa.agent` | Investigation agent: tool guard, runner, citation validator, rendering | Implemented, tested offline with a scripted model; the worker runs it only with live AI set, and no live draft has been accepted yet |
| `spa.eval` | Evaluation: the frozen development cases, the offline scorer and its report | Implemented, tested offline; no hosted run scored yet |
| `spa.mcp`, `spa.ml` | MCP server, anomaly model | Planned |
| `web/` | React + TypeScript UI, served by the API container | Implemented: status page, sign-in, the recovery queue, case evidence and decisions |

Package boundaries are enforced in CI by import-linter contracts and an AST check.

## Review cases (implemented)

- **Build.** After detection, the `cases` job reads every month of the tenant and each
  month's current duplicate run, groups the pairs into cases and computes each case's
  potential exposure, all in memory. It then publishes one fixed plan in short batches
  and a seal. A new build re-checks, under the tenant's case lock, that nothing it read
  has changed; each batch writes exactly its planned rows, and the database recomputes
  every batch and the whole build before the seal. A build that stops part-way is never
  resumed; the next one starts a new generation from the actual state.
- **Currency.** A case's evidence is current only while the newest build is sealed and
  every month it read is unchanged. Otherwise decisions are refused, and reads say so.
- **Decision.** One transaction: the tenant's case lock, shared, then the case row; a
  fresh sign-in checked against the database clock after the waits; the person's
  idempotency key; currency; the decision row; the case's move to the status the
  decision names; the audit row. The database refuses a decision that doesn't cite the
  case as it stands, or a case move without its decision.

## Review screens (implemented)

- **What they are.** React 19 with Material UI, built by Vite and served by the API
  container under a strict content security policy: same-origin scripts only, no
  frames, and requests only to this API and Microsoft sign-in. Material UI's styles carry
  a per-page nonce the server issues with each page. Built for company laptops and
  monitors (1280 to 2560 px wide); there is no phone or tablet layout.
- **What they show.** The signed-in organisation's recovery queue (exposure, evidence
  status and months checked; search by case ID or supplier across all of its cases;
  status, family and severity filters; numbered pages), and each case: a summary, its
  member payments, flags, decision history and linked cases, the decision form, and an
  AI investigation tab (request, state, who asked and when, and the draft with links to its
  evidence). Every value comes from the API; the data source and whether its records are
  published or synthetic come from each payment's import record.
- **What they decide.** Nothing on their own. The navigation and the decision form follow
  the permissions `/me` reports from the server's table, and the server checks again. A
  decision sends the version the person saw and an idempotency key; a step-up opens
  Microsoft's pop-up from the same click. An answer the browser can't confirm keeps the
  same request and key until a retry or a re-read of the case settles it, and a sign-out,
  account switch or page change drops every answer still in flight.

## AI boundary (implemented, with fakes only)

- **One gate for untrusted text.** A model reads a person's question or council evidence
  only inside a screened context, which only the gate builds: Prompt Shields has
  explicitly passed the question and every piece of evidence, personal data has been
  redacted, and the text has been escaped and wrapped as data. An attack, a check that
  can't answer or a malformed answer refuses the whole request; nothing is withheld and
  sent anyway.
- **One module calls AI services.** `adapters/metered.py` holds the only code that
  reaches Azure OpenAI, Prompt Shields or PII detection: keyless Entra tokens, one
  attempt with no retries or redirects, an absolute deadline and a 1 MB response cap. A
  static check refuses an AI endpoint path anywhere else.
- **Every attempt goes through the spend gate,** in a fixed order: reserve, token, a
  confirmed sent record, one request, then settle with the reported usage, or hold the
  attempt at its reserved maximum when the outcome isn't known. Without a configured
  spend ledger the gate refuses every reservation, so no AI service is called even with
  credentials.
- **Fakes by default.** Local runs and CI use deterministic fakes; CI has no AI endpoint
  or credential.
- **Logs carry counts, codes and timings,** never text.

### Where model inference runs (deployed, not yet called)

| Service | Deployment | Processing |
| --- | --- | --- |
| Chat (investigation agent, evaluation judge) | GPT-5.4 mini `2026-03-17`, Global Standard, 20K tokens a minute | May be processed in any Azure geography where the model is deployed |
| Embeddings | `text-embedding-3-large` v1, regional Standard, 10K tokens a minute | Within the UK geography; Microsoft may process across regions in it |
| Prompt Shields, personal-data detection | Content Safety and Language, F0 | Resources in UK South |

The resource is in UK South, and Microsoft keeps covered data at rest in its designated
geography, the UK. Global Standard is GPT-5.4 mini's only synchronous pay-per-token
deployment type in UK South; its batch and provisioned-throughput types don't fit an
interactive agent on a pay-per-use budget. Chat may run outside the UK, so it is sent one
case at a time, wholly synthetic or wholly published under a recorded open licence, under a
fixed question; anything else is refused before it is sent or reserved, local runs included
([ADR 0020](adr/0020-model-input-synthetic-or-open-licensed-published-data.md),
[DPIA](dpia.md)). That check is built and tested offline. The
deployments exist, but no model has been called, and payment-case quality is unmeasured. The
regionally processed alternative, GPT-4.1 mini, is deprecated, and this subscription's
eligibility to deploy it is unconfirmed.

## Spend ledger (implemented, tested offline)

Every real AI call first reserves its estimated maximum cost in one durable ledger, an
Azure Table shared by every environment and kept apart from the application database,
so rebuilding the app or the database never resets what has been spent.

- **One partition, atomic steps.** Reserve, send, settle, hold and release are each one
  entity-group transaction under ETag conditions. Reserving checks every cap: the
  month's total and development allocations, the run's budget and call count, the day's
  run count and the free-tier record quotas. Recording an outcome never fails for a
  cap; an outcome above a cap is recorded in full and switches spending off.
- **Sent at most once.** The send step is conditional on the month, the run and the
  reservation all being unchanged since they were checked, and on the worker still
  holding its lease. The process keeps a one-time token in memory and stores only its
  hash, so a restarted process can never send the same attempt again.
- **Unknown stays charged.** A timeout, cancellation or connection failure after the
  request was sent keeps the attempt at its maximum for the month. Only a late reply to
  the same process can settle it.
- **Amounts.** Integer micro-dollars, rounded up, priced from append-only price versions
  in the code. New months open at `v2`, the pinned chat model's rates (US$0.75 and US$4.50
  per million input and output tokens); a reservation always settles at its own version. Input is counted as UTF-8 bytes of exactly what is sent, plus fixed
  per-message and per-tool allowances: a conservative estimate until the first real calls
  calibrate it. Provider usage above the estimate switches spending off.
- **Runs.** An investigation run claims a fixed money ceiling and one of the day's runs.
  Its identity is derived from the tenant, investigation and attempt, so a retry finds
  the same claim. Closing a run releases unsent attempts, waits for sent ones, and then
  moves what was spent to the month once. A reconciler, which runs first in the worker
  and the daily job, finishes any claim or run whose deadline has passed.
- **Investigation requests.** An assurance analyst or compliance reviewer asks for an
  investigation of a case they can see (`POST /api/v1/cases/{id}/investigation`, with an
  idempotency key). Requests wait in the database in priority order (screening, then
  severity, exposure and age), and each tenant runs one at a time: a partial unique index
  holds the slot, and only the selected request has a queue event. Its first event claims
  the run's budget; the transaction that records it running hands ownership to a second
  event, so a stale or replayed event changes nothing. Every way a run ends (its outcome,
  a deferral for budget or the switch, a revoked requester, a task that goes dead in the
  worker or by an administrator's failure) frees the slot and picks the next in the same
  transaction. Ledger calls happen outside database transactions, and the next event is
  sent after commit or by the existing sweep. Until the worker is given a runner, a run is claimed
  and closed with nothing spent and ends `INCOMPLETE`; no case is ever shown as
  investigated.
- **Health and loss.** A read-only job copies the ledger into append-only, chained
  snapshots and publishes a health result; every reservation and send needs a recent,
  matching "OK". A missing or inconsistent row, or missing snapshot history, stops
  spending, and so does a failed check that couldn't publish its result, until a later
  check succeeds. Recovery charges the month's whole approved allowance (or more, if more is
  known), opens a new generation so older records can't move the totals, and adds only
  a reviewed top-up. Its daily workflow and the identities' grants are
  defined in Terraform, with an owner-run rollout to the running environment, and off
  until the ledger is applied; today it runs in tests and from the command line.
- **Owner commands.** `python -m spa.ledger` opens a month from a budget file reviewed
  on `main`, switches spending on or off, closes a month and records billing. Opening a
  month never switches it on; a fresh healthy snapshot must include it first. A budget
  file sets a month's starting limits only: `set-limits` changes any of them (runs a day,
  caps, per-call maxima, F0 records) at once, enabled or not. Each change writes a limits
  record and an audit of the limits before and after, and the snapshot comparison then
  expects the month to match that record. No limit goes below what is used or held:
  spending, today's runs and records, reservations and records held for evaluation.
  Records and owner audits pair one to one, in an unbroken sequence, with the limits
  before and after; a limit edited alone, or a record or audit out of line, is a
  mismatch. The comparison detects inconsistent edits, not a writer who forges every
  matching row. A write-off carries the latest limits its snapshot proves, through any
  number of write-offs, so approved spending is never charged as an overrun.

## Request paths (planned)

```mermaid
sequenceDiagram
  participant C as Client
  participant API as API (use case)
  participant DB as PostgreSQL
  participant Q as Queue
  participant W as Worker
  C->>API: POST /api/invoices
  API->>DB: one transaction: lock evidence, insert invoice,<br/>run local checks, write outbox row
  API-->>C: HELD / READY_FOR_REVIEW / CHECKS_PENDING
  API->>Q: publish after commit
  Q->>W: deliver (at least once)
  W->>DB: fenced lease, effect + dedup marker, commit
```

- **No external call inside a request transaction.** Companies House, the sanctions list
  and AI services are reached only by workers.
- **The outbox row is the work's single authority.** Its lease, generation and terminal
  state are updated in one row, so a stale worker can't commit after a takeover. This
  part is implemented: the dispatcher, worker, poison handling, replay and retention
  ([outbox lifecycle](data-model.md#outbox-lifecycle)); the invoice path above is not.

## Tenancy and security

- **One tenant is one paying organisation.** Its own people hold its memberships and make
  its decisions; the vendor hosts the platform and holds no business membership in any
  tenant. Tenants and their first members are provisioned by a controlled operator
  script, not a self-service portal. The same build can run for a single organisation
  with one tenant.
- **The tenant comes from the signed-in person's own live memberships.** An `X-Tenant`
  header can only choose among them; any other value is not found, so a tenant's
  existence isn't revealed ([choosing a tenant](security-model.md#choosing-a-tenant)).
  Roles apply only in the tenant they were granted in: an administrator of one tenant
  has nothing in another. Implemented.
- **PostgreSQL forced row-level security is the boundary,** with restrictive policies for
  compliance-only and auditor scopes. Every tenant table has it, a connection with no
  tenant set sees nothing, and security-definer functions take the tenant from the
  connection's context, never from an argument. Unique keys begin with the tenant, so
  the same supplier or payment reference in two tenants never collides. Implemented.
- **An id is never the boundary on its own.** By-id statements on the decision path also
  name the context's tenant, so another tenant's id reaches nothing even for a role that
  bypasses row-level security. Background jobs run under a service-mode context for one
  tenant at a time. Implemented.
- **The UI asks only for the signed-in organisation's data,** names that organisation from
  the server's tenant record, and never filters another tenant's records on the client.
  Signing out aborts pending requests, drops late answers and discards page state; API
  responses are never cached. Implemented.
- **Every feature is checked with at least two tenants:** each sees only its own data,
  totals and search results; identical business identifiers stay separate; a change in
  one leaves the other's identical record untouched; another tenant's id, header or
  address is not found; signing out and in as another organisation's user shows none of
  the first one's data; a role in one tenant grants nothing in another. Exports, reports
  and AI retrieval, when built, carry the same checks.
- Releasing an invoice requires every mandatory check to be current, passing and fresh
  at the moment of the final update; anything stale returns the invoice to
  checks-pending, and anything adverse holds it.
- The agent is read-only and bounded (calls, tokens, time). Every metered AI call is
  reserved against a spend ledger first. Every cited figure is recomputed from evidence.

## Operations

| Item | Status |
| --- | --- |
| Local stack: PostgreSQL 16 + pgvector, Azurite, API (`docker compose`) | Implemented |
| Background jobs: `python -m spa.jobs consume`, `dispatch`, `prune`, `ingest`, `normalize`, `resolve`, `detect`, `cases`, each as its own database login; exit status 1 when a run fails, 0 when it ran or the window refused it. `prune` and `ingest` need no queue settings | Implemented, run locally; scheduling arrives with deployment |
| CI gates: lint, strict typing, import contracts, integration tests, secret scan with self-test, dependency and image vulnerability gates, browser smoke | Implemented |
| Azure Container Apps (Consumption) deployment windows, managed identity, cost monitoring | Planned |

## Decisions

See the [ADR index](adr/README.md).
