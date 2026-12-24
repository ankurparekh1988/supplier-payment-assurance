# Supplier Payment Assurance

**Detect risk. Verify evidence. Protect payments.**

[![ci](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-1b2a41)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-1b2a41)
[![License: MIT](https://img.shields.io/badge/license-MIT-8a6a1f)](LICENSE)

Supplier Payment Assurance is a financial-control product for organisations that pay
suppliers. Finance teams check invoices before payment, payment-assurance teams
investigate duplicate and wrong payments after payment, compliance teams review supplier
screening, and internal and external auditors read the evidence without deciding cases.
Code calculates, AI explains, people decide.

The after-payment half is built. It imports an organisation's monthly spending file,
turns every record into a payment that reconciles to the file, groups the payments by
supplier, finds likely duplicate payments across months, and turns them into review
cases with an exact potential exposure that a payment-assurance analyst decides in the
review screen. Each run's findings are stored as immutable evidence the database itself
has checked. Invoice holds, screening and auditor evidence are planned. The AI
investigation is built and tested offline with a scripted model; it hasn't run with the
real model yet.

It runs as a vendor-hosted, multi-tenant service: each tenant is one paying organisation
that owns its records, members and decisions. *Brackenford Assurance* is the fictional
software vendor; it runs the platform and takes no part in a customer's payments,
recovery, compliance or audit. The demo organisations are representative, and their
ledgers come from UK councils' published spending data (Leeds today; Kent and Camden
next). No council is a customer, operator or endorser. There is no live payment system
behind it: it never executes or blocks a real payment, contacts a supplier or makes an
adverse decision on its own.

- **Built so far:** council ingestion, normalization, supplier resolution, cross-month
  duplicate detection and review cases decided by people in the review screen, with
  tenant isolation, sign-in and background work underneath. For AI: the safety boundary,
  the spend ledger, and the investigation runner with its citation validator, which is
  tested offline.
- **Correct before fast:** money is exact decimal, every count the database can derive
  from the stored rows is recounted by it, and a run either publishes complete, sealed
  evidence or nothing.
- **Measured, not assumed:** ingestion, normalization and supplier resolution are timed
  on a real Leeds month and on synthetic files at the design cap; duplicate detection is
  timed on synthetic data at the design cap. Every limit is written down with what
  happens beyond it.
- **Technology:** Python 3.12, FastAPI, PostgreSQL 16 with forced row-level security,
  Azure Storage Queues (Azurite locally), React, Docker and GitHub Actions.

## Who uses what, and when

Everyone below works for the paying organisation, except external auditors: they are
guests from an audit firm, not employees. Any auditor's access is limited to one engagement
and decides nothing.

| Stage | Who | Role | What they do | Status |
| --- | --- | --- | --- | --- |
| Before payment | Finance: AP clerk | `ap_clerk` | Registers invoices (simulated) | Planned |
| Before payment | Finance: AP approver | `ap_approver` | Releases or rejects a held invoice, never one they registered | Planned |
| After payment | Payment assurance (recovery or counter-fraud) | `assurance_analyst` | Reviews duplicate cases and records each decision | **Built**: review screen and API |
| Across the lifecycle | Compliance | `compliance_reviewer` | Reviews supplier sanctions screening | Planned |
| Read-only | Internal auditor, or external auditor (a guest) | `auditor` | Reads and exports the evidence in its engagement; when that access ends is not yet decided | Planned |
| Administration | The organisation's IT administrator | `admin` | Reads the audit log and recovers the organisation's own background work | **Built** (API); member management planned |

## Solution architecture

```mermaid
flowchart LR
  UI[React UI] --> API[FastAPI API]
  MCP["Read-only MCP clients<br/>(planned)"] --> API
  API --> UC[Use cases and authorization]
  UC --> PG[(PostgreSQL 16<br/>row-level security)]
  UC -- outbox --> Q[[Storage Queue]]
  Q --> W[Background workers]
  J[Jobs: ingest, normalize,<br/>resolve, detect, cases, prune] --> PG
  W --> AI["Azure OpenAI and AI services<br/>via a spend ledger<br/>(deployed, not yet called)"]
  W --> CH["Companies House<br/>(planned)"]
  W --> UKSL["UK Sanctions List<br/>(planned)"]
  classDef planned stroke-dasharray: 5 5
  class MCP,CH,UKSL planned
```

Components marked planned (drawn dashed) don't exist yet; everything else is
implemented. One modular monolith: the API, the jobs and the workers share a domain
layer with no I/O, and only adapters talk to outside services. Every request resolves a
tenant from the signed-in user's server-side membership, and the database enforces the
same boundary again with forced row-level security. Jobs run as their own unprivileged
logins. Model output never decides anything. The agent reads only case-scoped, read-only
views under the requesting analyst's own rights. The model picks typed claims; the server
checks each against the evidence the model was shown and writes every sentence and number
itself.
[Architecture overview](docs/architecture.md) and [decision records](docs/adr/).

## How it works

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

Details: [data sources](docs/data-sources.md) and the [data model](docs/data-model.md).

## The review screen

The payment-assurance analyst's workspace, for company laptops and monitors. It names the
signed-in organisation, and every figure comes from the API. The screen is included in the
deployed image. Its hosted browser check hasn't been run. These screenshots are from a
local run on synthetic records, which the screen labels as such.

![Recovery queue for a representative demo organisation: potential exposure, cases to review, months checked and evidence status, a search and filters on one line, and the case list](docs/media/review-queue.png)

![A case: a full-width summary, the member payments with their filters beside the decision form, and tabs for flags, decision history, linked cases and the AI investigation](docs/media/review-case.png)

- **Queue:** search by case ID or supplier across all the organisation's cases, filter by
  status, family and severity, and page through them. The potential exposure card shows
  what is still open, with the decided cases' share named beside it.
- **Case:** every fact once in the summary, then the evidence (member payments with date
  and amount filters, flags, decisions, linked cases) beside the decision.
- **Decision:** one of four reason codes on the version shown, after a fresh Microsoft
  sign-in when the last one is over 15 minutes old. A change by someone else, an answer
  that never arrived and a retry are each handled without recording twice. Outcomes
  appear in a pop-up at the top right. A repeated budget-holder query shows when the
  latest was and how many there have been.
- **AI investigation:** an analyst can request one and follow its state. A finished draft
  is labelled as AI-generated and not a decision, and is shown only to the person who
  requested it, while the case is unchanged. Each payment, flag or case fact it cites
  links to that evidence. No model runs yet, so a request ends without a draft; drafts
  have only been produced in tests with a scripted model.
- **Planned:** invoice controls, supplier screening and audit evidence appear in the
  navigation as planned, each only to the roles whose permissions cover it.

## Implementation status

| Capability | Status |
| --- | --- |
| Service shell, bounded health and readiness, React status page, one container image | **Implemented** |
| Domain contracts: exact money, UK dates, typed ids, state machines ([contracts](docs/domain-contracts.md)) | **Implemented** |
| Database foundation: least-privilege roles, forced row-level security per tenant, append-only audit, catalog conformance checks | **Implemented** |
| Sign-in and authorization: Entra tokens, tenant from live membership, idle sessions with step-up, role permissions ([security model](docs/security-model.md)) | **Implemented** (locally signed tokens in CI; verified once against a real Entra sign-in) |
| Background work: signed queue messages, fenced leases, recovery sweep, poison handling, replay | **Implemented**; investigations run as background tasks |
| Council ingestion, normalization and supplier resolution (Leeds) | **Implemented**, and run on real Leeds months locally |
| Duplicate detection across months, with credit handling and sealed evidence | **Implemented**; measured on synthetic data at the design cap, not yet run on real months |
| Review cases with potential exposure, and audited human decisions: API and review screen (recovery queue, case evidence, decisions with step-up and conflict handling) | **Implemented**; the review screen is included in the deployed image. Its hosted browser check hasn't been run |
| AI safety boundary: Prompt Shields, personal-data redaction and wrapping of untrusted text, keyless Azure AI adapters behind a spend gate ([security model](docs/security-model.md#untrusted-text-and-ai-services)) | **Implemented** and tested with deterministic fakes; no AI service has been called |
| Durable AI spend ledger: atomic reservations, send-at-most-once, unknown outcomes held, run budgets, snapshots with fail-closed checks, owner controls ([architecture](docs/architecture.md#spend-ledger-implemented-tested-offline)) | **Implemented**; tested offline, in memory and on the local storage emulator. Its Azure table, snapshot store and grants are deployed, and the daily snapshot runs in Azure |
| Investigation requests: one at a time per tenant in priority order, budget claimed from the spend ledger, deferrals and failures visible, never shown as investigated ([architecture](docs/architecture.md#spend-ledger-implemented-tested-offline)) | **Implemented** and deployed with the API and worker; tested offline. The runner and citation validator are implemented and tested offline with a scripted model, but the worker doesn't run them yet, so investigations still end `INCOMPLETE` |
| Agent read path for the investigation agent: read-only views under the requester's live, locked rights, pinned to one case revision; a tool guard with fixed bounds; sealed evidence and a per-request model input manifest ([ADR 0017](docs/adr/0017-delegated-agent-reads.md), [ADR 0018](docs/adr/0018-sealed-evidence-and-model-visible-citations.md)) | **Implemented** and tested offline on PostgreSQL 16, where the investigation runner uses it with a scripted model; the worker doesn't run it yet, so investigations still end `INCOMPLETE` |
| Investigation runner and cited case-file draft: one bounded run per request, typed claims the server checks against the values the model was shown, server-written sentences, per-run spend and authority checks at every send, the case's head and version checked again before a draft is published, and the draft shown on the case page to its requester only, with links to the evidence it cites ([ADR 0019](docs/adr/0019-typed-case-file-draft.md)) | **Implemented** and tested offline with fakes; the worker doesn't run it yet, so investigations still end `INCOMPLETE` |
| Invoice holds before payment, anomaly detection, sanctions and ownership screening, retrieval over council rules, AI evaluation, auditor evidence export, read-only MCP server | Planned |
| Hosted window, database side: Entra database and queue sign-in, window state with admission in every transaction, checkpoint and verified restore, qualification, hosted maintenance ([data model](docs/data-model.md#window-state-and-checkpoints)) | **Implemented**, tested locally; checkpoint and restore not used hosted (disaster recovery out of scope) |
| Azure infrastructure and deployment: Terraform for the persistent bootstrap and the platform; one deploy workflow (infrastructure, image, database, smoke test) and a teardown ([deployment](docs/deployment.md)) | **Deployed** to Azure (UK South): `deploy` green end to end, smoke test passing. Hosted, on synthetic data: the campaign through the whole pipeline with publication lock holds of 0.132 s at most, and Entra sign-in, case reads, a decision with replay and conflicts, tenant isolation and the audit event through the deployed API ([hosted evidence](docs/evidence/hosted-cp1.md)) |
| AI control plane: Content Safety and Language (F0), and an Azure OpenAI account with a pinned GPT-5.4 mini chat deployment (Global Standard) and regional embeddings, Entra only, data access granted to the worker only ([deployment](docs/deployment.md#ai-control-plane-spa-39-cp)) | **Deployed** to Azure (UK South). The app still runs with fake AI services: no model or safety service has been called |

### Where the planned agent's model runs

The demo uses generated payment records in the Leeds format. For the planned
investigation agent we chose GPT-5.4 mini on an Azure Global Standard deployment in a UK
South resource, for its tool support and its service life (scheduled retirement
21 September 2027). Global Standard is its only synchronous pay-per-token deployment type
in UK South; batch and provisioned-throughput types exist but don't fit. Global Standard may process prompts and responses outside the UK;
Microsoft keeps covered data at rest in the UK. The design sends that model only generated
records and fixed demo questions, and refuses anything else before sending. That check is
built and tested offline. Embeddings use regional Standard in UK South, processed within the UK
geography (Microsoft may process across regions in it); the two safety services are UK
South resources. The accounts and
deployments exist in Azure, but the app still runs with fake AI services: no model has been
called, and payment-case performance is unmeasured. Real council
records stay outside this inference path
([ADR 0016](docs/adr/0016-global-standard-for-generated-demo-data-only.md),
[DPIA](docs/dpia.md)).

## Performance and scalability

Every figure here is a recorded measurement on one laptop (local PostgreSQL 16 in
Docker), from the evidence pages linked below. Real Leeds data and synthetic files at
the design cap are labelled apart. The figures show cost and correctness at real and
synthetic design-cap sizes; they aren't hosted throughput.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/stats-dark.svg">
  <img alt="On synthetic design-cap data, 1.1 million payments read by one duplicate detection across 11 monthly versions, and 4,900 planted duplicate pairs found exactly with 494,330 comparisons; 19,043 real Leeds payments normalized with 0 rejected and a total that matches the file exactly; on synthetic data, 2.1 million rows ingested, normalized and resolved through the real jobs in 688.5 s" src="docs/media/stats-light.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/stage-timings-dark.svg">
  <img alt="Seconds per month version, real Leeds month (19,043 records) then synthetic design-cap file (100,000 records, slowest run). Staging: 0.75 s and 3.1 s. Normalization: 0.91 s and 6.12 s. Supplier resolution: 0.49 s and 0.82 s, the typical cap workload with 5,000 new suppliers" src="docs/media/stage-timings-light.svg">
</picture>

- **One real month** (Leeds, September 2026, 19,043 records): the three steps were timed
  separately, and their times add up to about two seconds; it wasn't one end-to-end run.
  Peak job memory stays near 160 MiB.
  [Ingestion](docs/evidence/ingest-leeds-2026-09.md),
  [normalization](docs/evidence/normalize-leeds-2026-09.md),
  [resolution](docs/evidence/resolve-leeds-2026-08-09.md).
- **Synthetic files at the 100,000-record design cap**, about five times a real Leeds
  month, keep every transaction inside the 10-second deadline. Normalization's slowest
  run, 6.12 s, misses its own 6-second target (see
  [limitations](#limitations-and-trade-offs)). The 0.82 s resolution is the typical cap
  workload, 5,000 new suppliers; the worst case, 100,000 names that are all new, takes
  15.58 s in short transactions.
- The real month was staged with the first implementation; batched inserts since then
  stage 20,000 synthetic records in under 0.6 s.

**Duplicate detection at the design cap** reads the most one run can: 11 monthly versions
of 100,000 synthetic payments, with 4,900 planted duplicate pairs and a second tenant of
1 million rows ([evidence](docs/evidence/detect-full-size-local.md)).

| Measure | Result |
| --- | ---: |
| Whole detection job | 38.0 s |
| Reading the 11 versions | 24.5 s |
| Publication, one transaction | 2.02 s |
| Period locks held by publication (objective under 2.0 s) | **2.002 s**, see [limitations](#limitations-and-trade-offs) |
| Peak worker memory | 1.21 GiB |

Detection's in-memory matching has a 120-second computation budget, which bounds the
computation only, not the whole job. After the data was built, the retention job deleted
the 2.1 million staged rows in three bounded runs of 5.3, 4.9 and 2.2 s.

## Engineering highlights and design decisions

- **The database checks the work, not just the code.** Normalization, supplier resolution
  and duplicate publication each end with the database recounting what was written and
  refusing the commit if any count, digest or slot set differs. A duplicate run can't
  commit without its seal, and nothing can be added to a sealed run. Totals the database
  can't derive from stored rows (pairs under £500, references too long to check) are
  computed by detection, labelled as such, and covered by the evidence digest and the
  oracle.
- **Evidence is immutable and pinned.** Supplier and duplicate rows are insert-only:
  updates and deletes are refused even for the table owner. A run records the exact
  snapshot it read; when any month in its scope changes, it stops being served as
  current and the next run replaces it, with the old one kept as history.
- **Idempotent effects, reconciled commits.** A lost commit is read back and confirmed
  against what it would have written, never replayed blindly. Two runs of the same work
  at once publish once, with one audit row. Repeat imports of the same bytes stage
  nothing.
- **Supplier keys are deterministic.** The same spelling always gives the same key under
  a fingerprinted rule, a fast path for plain-ASCII names is tested to give exactly the
  general path's keys, and every completion is checked against a recount taken straight
  from the payments.
- **An independent oracle.** Duplicate detection is checked against a brute-force
  implementation of the written rule on generated data. It found a real defect before
  review: one reference rule was flagging two earlier payments where the rule allows only
  the nearest.
- **Background work is fenced, not trusted.** A queue message only names a signed
  database row; each write repeats the lease owner and generation, so a worker that
  stalled and lost its lease can't commit over its successor.
- **Plans tested under stale statistics.** The write paths are executed with forced
  custom and generic plans while the planner believes the tables are empty, and must
  read a bounded number of rows per inserted row. The one state known to defeat that is
  refused before any write (see [limitations](#limitations-and-trade-offs)).
- **Refusals are outcomes.** Over a cap, an unfrozen rule, a pending month or an
  unsupported source each give a distinct result that writes nothing. Nothing is
  silently truncated, and no limit is relaxed to make a run pass.

## Security and quality

Token validation, membership-based tenant selection, the permission matrix and the
database layer are implemented today; separation-of-duties rules arrive with the
business features. The citation validator is implemented and tested offline; the spend
ledger is deployed.

```mermaid
flowchart TB
  subgraph Untrusted
    B[Browser and MCP clients]
    D[Council files, PDFs,<br/>third-party text]
    M[Model output]
  end
  subgraph Trusted enforcement
    T[Entra token validation<br/>+ server-side membership<br/>implemented]
    A[Use-case authorization<br/>permission matrix implemented]
    R[(PostgreSQL forced RLS<br/>implemented)]
    V[Citation validator]
    L[Spend ledger]
  end
  B --> T --> A --> R
  D -->|screened, delimited| M
  M -->|tool calls via fixed templates| A
  M -->|draft| V
  A -->|every metered call| L
```

- **Tenant isolation as each real login.** Every database test connects as the role that
  really runs the code. A registry of every table, policy, grant and function is
  compared with the live catalog, and each check is shown to fail on a deliberately
  broken schema. With the same two real months loaded in two tenants, the worker login
  saw 0 rows of the other tenant, checked from both sides
  ([evidence](docs/evidence/resolve-leeds-2026-08-09.md#tenants-stay-apart)).
- **Sign-in fails closed.** Only this API's access tokens pass, a session starts only
  from a fresh, nonce-bound sign-in, and unavailable signing keys give 503, never a false
  401. Step-up is rate-limited on the verified person and in total.
- **A closed window admits nothing.** Every runtime transaction asks the window state
  first, under a lock that a transition to closing waits on, so no write lands after the
  window starts closing. The full backup is taken by the one role allowed to read every
  tenant, which logs in only for that step; the restore is verified against the backup's
  row counts and a fingerprint of every owner, grant and policy before anything is
  deleted.

Every pull request runs the same gates
([latest results](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml?query=branch%3Amain)):

- **Tests:** unit and architecture tests, plus 1,081 integration test cases on PostgreSQL 16
  and the Azurite queue emulator together, each as a real login with a fresh random
  password. A skipped test fails the run.
- **Code:** Ruff, strict mypy, and import contracts that keep I/O out of the domain and
  cloud SDKs inside adapters.
- **Migrations:** each upgrades, downgrades and upgrades again to an identical catalog,
  and refuses to downgrade over data it would lose.
- **Supply chain and secrets:** dependency audits for Python and the web app, a secret
  scan of the full history (with a self-test that plants and detects a credential), and
  an image gate that fails on any fixable HIGH or CRITICAL finding.
- **Review screen:** browser tests drive the built UI against the real API and a fresh
  PostgreSQL 16 as each role: search and paging, every evidence tab, decisions with
  step-up, conflicts, unconfirmed answers and retries, sign-out and tenant isolation.
- **Smoke:** the built image migrates a fresh database, connects as the unprivileged app
  role, carries no test code or test routes, and survives a database outage and
  recovery in browser checks.

The charts on this page are drawn from the evidence by
[`scripts/readme_charts.py`](scripts/readme_charts.py), which refuses a figure unless
every number it shows appears in its quoted evidence.

## Limitations and trade-offs

- **Demo records are synthetic, and say so.** The hosted environment and the local demo
  run on generated months in Leeds's published file layout. Each payment's provenance
  comes from its own import record, so the review screen labels these "Synthetic data"
  and states that their exposure is not an actual council loss: they are no council's
  real ledger. Months imported from a council's published file under a recognised open
  licence read as published expenditure; anything else, including an unrecognised licence,
  reads as unknown, never as published.
- **Historical data only.** There's no live payment system and no live data volume, so
  the size limits (100,000 records per file, 11 months per detection, 10,000 flags per
  run and the rest) are declared design assumptions, each with a safe refusal beyond it,
  not capacities proven under load
  ([declared limits](docs/evidence/detect-full-size-local.md#declared-limits)). The
  platform is deployed to Azure with synthetic data only, and no production readiness is
  claimed.
- **Hosted checks are functional, on a small environment.** The campaign ran Leeds-size
  synthetic months through the whole pipeline, and the case flow ran through the deployed
  API with a real Entra sign-in ([hosted evidence](docs/evidence/hosted-cp1.md)). The
  environment scales to zero on the smallest tiers, so a cold start takes about 24 s, and
  none of it is hosted throughput. Database and queue sign-in run on the real server for
  every deploy; locally they are covered by a non-superuser administrator and a password
  standing in for the token.
- **One job at a time, locally.** At the design cap, publishing a month's duplicate
  candidates held its period locks for 2.002 s, just over the 2.0-second objective. An
  import or normalization of the same months at that moment could time out and roll
  back safely. The objective and every timeout stay as they are; publication time and
  lock contention will be measured again on the hosted configuration before any
  concurrent operation.
- **Stale statistics stop a job before it writes.** A table whose statistics record no
  live rows on nonzero pages looks empty to the planner, and a write's key checks can then
  scan the tenant instead of probing one row. That follows an ANALYZE while the table held
  only dead rows, or one that overlapped another transaction's uncommitted insert (both
  reproduced in tests). Every write transaction checks its tables for that state
  first and refuses with `MAINTENANCE_REQUIRED` (exit status 3): nothing in it is written,
  earlier committed work stays, and nothing incomplete becomes current. The table owner's
  `maintain` command (see [getting started](#getting-started)) clears the state and fails
  if it can't, for example while an open snapshot keeps the dead rows. This covers the
  supported one-job-at-a-time local operation; it isn't a guarantee about plans, and
  hosted or concurrent operation will be assessed separately
  ([details](docs/data-model.md#duplicate-candidates)).
- **Missed targets are recorded, not hidden.** Normalizing a 100,000-record file takes up
  to 6.12 s against a 6-second target, which is kept; resolving 100,000 all-new names
  takes 15.58 s against 20 s, after its first measurement of 27.9 s missed an earlier
  6-second target.
- **Staging is short-lived by design.** Imported council records can be read from private
  staging for up to 168 hours, and are deleted earlier once their normalization is
  verified; anything held past its deadline is reported as overdue. After that, a
  version can be re-checked only if the publisher still serves the same bytes.
- **Councils publish different things** ([details and sources](docs/data-sources.md)):

  | Council | Publisher's statement |
  | --- | --- |
  | Leeds | All transactions; some details redacted for commercial or data-protection reasons |
  | Camden | Transactions over £500 |
  | Kent | Invoices and credits over £250 net of VAT; excludes payments relating to children and vulnerable adults; original payments without later corrections. **Not used until reuse terms are confirmed.** |

  So the common £500 view isn't complete or like-for-like across councils.
- **Cases are decided on current evidence only.** While cases are rebuilt, or after a
  new month arrives and before they are, a decision is refused rather than made on stale
  evidence. A decision isn't carried to a republished month's cases; the new case is
  decided again. Auditors can't read cases yet.
- **Laptops and monitors only.** The review screen is an internal tool laid out for
  screens 1280 to 2560 px wide; there is no phone or tablet layout.
- **Duplicate candidates are leads, not findings.** There are no labelled duplicates to
  measure precision or recall against. Same-supplier pairs under £500 are counted, not
  flagged. Leeds references identify single lines, so the reference rules don't run on
  Leeds data. A month's candidates stay incomplete until the later months that can hold
  its partners and credits are published.

## Getting started

Prerequisites: Docker, [uv](https://docs.astral.sh/uv/), and Node 22.12 or later for UI
development (see `web/.nvmrc`).

```bash
cp .env.example .env              # then choose the three passwords it lists
docker compose up --build         # PostgreSQL, role setup, migrations, then the API
uv sync --locked                  # Python environment from the lockfile
uv run --locked pytest            # unit and architecture tests
```

The stack provisions the database roles and runs migrations as one-shot services before
the API starts, on new and existing volumes alike; the API connects as the unprivileged
`spa_app`. Open <http://127.0.0.1:8000> for the status page and `/docs` for the API.
Sign-in is off by default (its routes return 503); the settings that turn it on are in
the [security model](docs/security-model.md#configuration).

Integration tests run when `SPA_TEST_DATABASE_URL` names the administrator of a
**disposable**, local PostgreSQL 16 cluster and `SPA_TEST_CLUSTER_DISPOSABLE=1` confirms
it: the suite creates its own databases and resets role passwords. It checks the opt-in
and a loopback host before connecting, refuses URL query parameters (they can redirect
the connection), and refuses a cluster that holds anything else. Queue tests need
`SPA_TEST_QUEUE_CONNECTION=UseDevelopmentStorage=true` and accept nothing else.
Optional local hooks: `uv run --locked pre-commit install`.

The review screen's browser tests use the same disposable cluster, through a test-only
launcher that signs people in with a local key:
`cd web && npm ci && npm run build:e2e && npm run build:nocfg && npm run test:review`.

Background jobs run from a checkout against the same stack, each as its own login
(set the optional worker and dispatcher passwords in `.env`, then
`SPA_DATABASE_URL`, `SPA_QUEUE_CONNECTION=UseDevelopmentStorage=true`,
`SPA_ENVELOPE_KEY` and `SPA_WINDOW_STATE=local-open`):
`uv run python -m spa.jobs consume`, `dispatch` or `prune`.

**Council data** is processed one job at a time, each as the worker login (set
`SPA_LOCAL_WORKER_PASSWORD` in `.env`; ingestion fetches from Data Mill North). A job
that finds a table it writes in the stale-statistics state exits with status 3 and names
the stage. The table owner then runs `maintain` for that stage and the job is run again:

```bash
set -e                     # stop at the first failure
TENANT=00000000-0000-0000-0000-000000000000    # your tenant's id
docker compose stop api    # maintenance refuses while an application login is connected
set -a; . ./.env; set +a    # the local passwords, into this shell only
export SPA_MIGRATOR_DATABASE_URL="postgresql+asyncpg://spa_migrator@127.0.0.1:${SPA_LOCAL_DB_PORT:-5432}/spa"
export SPA_MIGRATOR_DATABASE_PASSWORD="$SPA_LOCAL_MIGRATOR_PASSWORD"
maintain() {               # the owner's VACUUM (ANALYZE) of one stage's tables, verified
  uv run python -m spa.db.maintain --stage "$1" --target "127.0.0.1:${SPA_LOCAL_DB_PORT:-5432}/spa"
}
maintain normalize         # an existing database: ingestion also normalizes
docker compose run --rm jobs ingest leeds --tenant "$TENANT" --period 2026-09 --no-resolve
MANIFEST=00000000-0000-0000-0000-000000000000  # the version's id, from the ingest log
maintain resolve
docker compose run --rm jobs resolve --tenant "$TENANT" --manifest "$MANIFEST" --no-detect
maintain detect
docker compose run --rm jobs detect --tenant "$TENANT" --manifest "$MANIFEST" --no-cases
maintain cases
docker compose run --rm jobs cases --tenant "$TENANT"
```

`maintain` accepts only a loopback target that the configured connection names exactly
(an explicit port and no URL query parameters, which could redirect it). That binds the
local configuration, not the server's identity. It checks that it is the schema's owner
(and nothing more privileged) on this code's schema, and that no application login is
connected; then it verifies that each table was vacuumed and analyzed and that none is
left in the stale state. Run nothing else against the database meanwhile. Ingestion stages and normalizes the month; `--no-resolve`, `--no-detect` and
`--no-cases` stop the jobs chaining into the next step. A case build stopped between
batches stays open until its publication deadline passes (`cases` reports it in
progress), then the next run completes it.
To retry a version that wasn't normalized, run `maintain normalize`, then `normalize --tenant
"$TENANT" --manifest "$MANIFEST" --no-resolve`. `resolve --limit N` resolves the tenant's
oldest unresolved versions, and `detect --tenant "$TENANT"` detects the oldest current
versions without a current run (`--from-period YYYY-MM` resumes after a refusal).
Without the flags, one job chains every step, and stops at the first step that needs
maintenance.

## Documentation

- [Architecture overview and scope](docs/architecture.md) and
  [decision records](docs/adr/)
- AI investigation decisions:
  [delegated agent reads](docs/adr/0017-delegated-agent-reads.md),
  [sealed evidence and citations](docs/adr/0018-sealed-evidence-and-model-visible-citations.md),
  [the typed case-file draft](docs/adr/0019-typed-case-file-draft.md)
- [Domain contracts](docs/domain-contracts.md)
- [Data model, roles and row-level security](docs/data-model.md)
- [Data sources and licences](docs/data-sources.md)
- [Security model: sign-in, tenants, sessions and permissions](docs/security-model.md)
- [Data protection impact assessment](docs/dpia.md)
- Local evidence on real data:
  [ingestion](docs/evidence/ingest-leeds-2026-09.md),
  [normalization](docs/evidence/normalize-leeds-2026-09.md),
  [supplier resolution](docs/evidence/resolve-leeds-2026-08-09.md);
  at the design cap: [duplicate detection](docs/evidence/detect-full-size-local.md)
- [Evidence index](docs/evidence/README.md): every CI, local and hosted evidence page

## License

[MIT](LICENSE) for this repository's code and documentation. Third-party data keeps its
own licence; see [docs/data-sources.md](docs/data-sources.md).
