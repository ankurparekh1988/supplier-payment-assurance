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
| `spa.db` | Engines, sessions, migrations, query modules | Implemented: migrations through `0008`, a store per use case, the readiness probe |
| `spa.main` | Composition root: the only module that wires adapters into the API | Implemented |
| `spa.domain` | Pure rules: money, dates, IDs, state machines, boundary records | Implemented: [domain contracts](domain-contracts.md) |
| `spa.adapters` | The only modules that import cloud SDKs and talk to outside services | Implemented: Entra token verifier, Storage Queue (tested on Azurite), Leeds spending catalogue and download |
| `spa.worker`, `spa.jobs` | Queue worker loop; job composition root (worker, dispatcher, retention, council ingestion, normalization, supplier resolution, duplicate detection, case build) | Implemented, run locally; no business handlers yet |
| `spa.agent`, `spa.mcp`, `spa.ml`, `spa.eval` | Investigation agent, MCP server, anomaly model, evaluation | Planned |
| `web/` | React + TypeScript UI, served by the API container | Implemented: status page |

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

## Tenancy and security (planned)

- **One tenant is one paying organisation.** Its own people hold its memberships and make
  its decisions; the vendor hosts the platform and holds no business membership in any
  tenant. Tenants and their first members are provisioned by a controlled operator
  script, not a self-service portal. The same build can run for a single organisation
  with one tenant.
- A tenant comes only from the signed-in user's server-side membership, never from a
  header or a request body. PostgreSQL forced row-level security enforces the same
  boundary again, with restrictive policies for compliance-only and auditor scopes.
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
