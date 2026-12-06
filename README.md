# Supplier Payment Assurance

**Detect risk. Verify evidence. Protect payments.**

[![ci](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-1b2a41)
![FastAPI](https://img.shields.io/badge/FastAPI-async-1f6f6b)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16%20%2B%20pgvector-1b2a41)
[![License: MIT](https://img.shields.io/badge/license-MIT-8a6a1f)](LICENSE)

An assurance service for UK public-sector supplier payments, built in small reviewed
increments. **Planned:** find likely duplicate and anomalous payments in published
council spending data, screen suppliers and their owners against the UK Sanctions List,
and hold new invoices fail-closed until every mandatory check is current. A bounded,
read-only agent will draft evidence-cited case files; a person makes every decision.
The [status table](#status) shows what exists today.

> **Brackenford Assurance** is a fictional demonstration company. Leeds, Kent and Camden
> are planned data sources, not customers or endorsers.

## Status

The project is built in small, independently reviewed increments. This table shows what
exists **today**; everything else on this page is labelled as planned.

| Capability | Status |
| --- | --- |
| Service shell: FastAPI `/health` and bounded `/ready`, React status page, one container image | **Implemented, tested** |
| Domain contracts: exact GBP money (no floats), UTC and London-date rules, typed IDs, invoice / case / investigation state machines, validated boundary records ([contracts](docs/domain-contracts.md)) | **Implemented, tested** (property tests; every state transition checked) |
| CI: lint, strict typing, import-boundary contracts, PostgreSQL integration tests, secret scanning with a self-test, dependency and image vulnerability gates, browser smoke tests | **Implemented, runs on every PR** |
| Database foundation: least-privilege roles, forced row-level security per tenant, membership bootstrap, outbox metadata, append-only audit, catalog conformance checks ([data model](docs/data-model.md)) | **Implemented, tested** (real PostgreSQL 16, as each login role) |
| Sign-in and authorization: Entra access-token validation, tenant selection from live memberships, 15-minute idle sessions with nonce-bound step-up, the role permission matrix, membership locking for sensitive actions, admin-only audit read ([security model](docs/security-model.md)) | **Implemented, tested** with locally signed tokens on real PostgreSQL 16; full step-up flow also verified locally against a real Entra sign-in |
| Background work: signed queue messages, fenced worker leases, a recovery sweep, poison handling after five failures, admin replay and fail, 45-day retention ([outbox lifecycle](docs/data-model.md#outbox-lifecycle)) | **Implemented, tested** on real PostgreSQL 16 and the Azurite queue emulator; no business task types yet |
| Council ingestion: an operator-triggered import of one Leeds month into private staging, with a provenance manifest per file version, all-or-nothing staging, access to staged rows ending exactly 168 hours after staging, and bounded deletion after that ([what it keeps](docs/data-sources.md#what-ingestion-keeps)) | **Implemented, tested** on real PostgreSQL 16 with synthetic files; one real month imported locally ([evidence](docs/evidence/ingest-leeds-2026-09.md)) |
| Normalization: every staged record becomes exactly one payment (exact GBP, credits and blank or redacted names kept) or one coded rejection, reconciled by the database in the same transaction; a sign-aware £500 view ([how a record becomes a payment](docs/data-sources.md#how-a-leeds-record-becomes-a-payment)) | **Implemented, tested** on real PostgreSQL 16 with synthetic files; one real month normalized locally, matching an independent count of the file ([evidence](docs/evidence/normalize-leeds-2026-09.md)) |
| Supplier resolution: named payments grouped into tenant-local suppliers by a frozen, versioned name rule (case, punctuation, diacritics and legal-form spellings unified; legal forms kept apart); blank and redacted payments never resolved; immutable rows, published per version only when the database's own recount matches ([how suppliers are kept](docs/data-model.md#suppliers)) | **Implemented, tested** on real PostgreSQL 16 with synthetic data; two real months resolved locally in two tenants, matching an independent recount ([evidence](docs/evidence/resolve-leeds-2026-08-09.md)) |
| Duplicate candidates: same-supplier and near-alias pairs within a frozen, versioned rule, found across months by payment date; a credit suppresses a pair only when it matches uniquely and every month that could hold a competitor was read; immutable run-scoped evidence published by a database-checked seal ([how candidates are kept](docs/data-model.md#duplicate-candidates)) | **Implemented, tested** on real PostgreSQL 16 with synthetic data and an independent brute-force oracle; measured once locally at full size, 1.1 million payments in 38 s ([evidence](docs/evidence/detect-full-size-local.md)); not yet run on real council data |
| Anomaly detection, sanctions and ownership screening | Planned |
| Invoice holds, investigation agent, document extraction, MCP server, evaluation | Planned |
| Azure deployment | Planned; nothing is deployed yet |

## Architecture (planned)

```mermaid
flowchart LR
  UI[React UI] --> API[FastAPI API]
  MCP[Read-only MCP clients] --> API
  API --> UC[Use cases and authorization]
  UC --> PG[(PostgreSQL 16 + pgvector<br/>row-level security)]
  UC -- outbox --> Q[[Storage Queue]]
  Q --> W[Background workers]
  W --> AI[Azure OpenAI and AI services<br/>via a spend ledger]
  W --> CH[Companies House]
  W --> UKSL[UK Sanctions List]
```

Every request resolves a tenant from the signed-in user's server-side membership; the
database enforces the same boundary again with forced row-level security. Model output
never decides anything: the agent can only read through fixed query templates, and every
number it cites is recomputed from registered evidence. Details:
[docs/architecture.md](docs/architecture.md) and the [ADRs](docs/adr/).

## Security model

Token validation, membership-based tenant selection, the permission matrix and the
database layer are implemented today; separation-of-duties rules arrive with the
business features, and the citation validator and spend ledger are planned.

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

## Engineering notes

- **Bounded readiness.** `/ready` runs one real `SELECT 1` inside a 2-second budget that
  covers connection setup too, so a hung database yields a fast 503 instead of a hung
  probe. Tests drive real PostgreSQL through outage, black-hole and recovery.
- **Architecture rules are tested.** Import contracts and an AST check keep I/O out of the
  domain layer and cloud SDKs inside adapters; each rule has a test that proves it fails.
- **Tenant isolation is tested as each real login.** Every role connects with its own
  credentials and is checked for unset-tenant, cross-tenant, pooled-connection and
  column-level access. A registry of every table, policy, grant and function is compared
  with the live catalog, and each check is proven against a deliberately broken schema.
- **Sign-in fails closed.** Only delegated v2 access tokens for this API pass, with
  every relied-on claim required explicitly. A session starts only from a nonce-bound
  fresh sign-in that's newer than anything recorded, so a replayed proof or an older token
  can't revive it. Unavailable signing keys give 503, never a false 401, and a refused
  request never extends a session.
- **Background work is fenced, not trusted.** A queue message only names a database
  row and is signed; the worker rechecks the row and the person behind it before
  acting. Each write repeats the lease owner and generation, so a worker that stalled
  and lost its lease can't commit over its successor, and the effect, its dedup marker
  and completion commit together. Interleavings are tested with real transactions and
  database time, not sleeps.
- **The secret scanner is tested too.** CI plants a random credential in a throwaway git
  history at run time and checks the scan rejects it, including after it's deleted.

## Running it locally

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
`spa_app`. Integration tests run when `SPA_TEST_DATABASE_URL` names the administrator of
a **disposable**, local PostgreSQL 16 cluster and `SPA_TEST_CLUSTER_DISPOSABLE=1` confirms
it: the suite creates its own databases and resets role passwords. It checks the opt-in
and a loopback host before connecting, refuses URL query parameters (they can redirect
the connection), and refuses a cluster that holds anything else.
Optional local hooks: `uv run --locked pre-commit install`.

Background jobs run from a checkout against the same stack, each as its own login
(set the optional worker and dispatcher passwords in `.env`, then
`SPA_DATABASE_URL`, `SPA_QUEUE_CONNECTION=UseDevelopmentStorage=true`,
`SPA_ENVELOPE_KEY` and `SPA_WINDOW_STATE=local-open`):
`uv run python -m spa.jobs consume`, `dispatch` or `prune`. Queue tests need
`SPA_TEST_QUEUE_CONNECTION=UseDevelopmentStorage=true` and accept nothing else.

Council ingestion runs in the app container as the worker (set
`SPA_LOCAL_WORKER_PASSWORD` in `.env`; it fetches from Data Mill North):
`docker compose run --rm jobs ingest leeds --tenant <uuid> --period 2026-09`. A new
version is normalized straight after staging, then its suppliers are resolved;
`docker compose run --rm jobs normalize --tenant <uuid> --manifest <uuid>` retries a
version that wasn't normalized, and `docker compose run --rm jobs resolve --tenant <uuid>
--manifest <uuid>` one whose suppliers weren't resolved (`--limit N` instead resolves
the tenant's oldest unresolved versions). Once a version is resolved, the duplicate runs
whose months it can affect are detected again; `docker compose run --rm jobs detect
--tenant <uuid>` detects the oldest current versions without a current run
(`--manifest <uuid>` for one, `--from-period YYYY-MM` to resume after a refusal).

Open <http://127.0.0.1:8000> for the status page and `/docs` for the API. Sign-in is
off by default (its routes return 503); the settings that turn it on are in the
[security model](docs/security-model.md#configuration).

## Scope

- **In scope:** operator-triggered council imports of bounded history (a few months per
  council), source-specific adapters, provenance, normalization, rejection handling and
  idempotency; automated sanctions-list refresh with supplier re-screening; review cases
  decided by people; durable background processing, recovery and retention.
- **Possible later, not committed:** scheduled council imports, multi-year backfills,
  resumable imports of very large files, a CSV upload screen, more councils,
  record-level sanctions deltas, selective re-screening, faster or push-driven sanctions
  refresh, email/SMS/Teams notifications, automatic model retraining.
- **Out of scope:** a general web-scraping or ETL platform, automatic schema discovery,
  a data lake or warehouse, a separate sanctions service, executing payments, and
  automatic adverse compliance decisions.

## Limitations

- Nothing is deployed, and no production readiness is claimed.
- Imported council records can be read from private staging for exactly 168 hours.
  Deletion follows on the next retention run, in bounded batches; anything still held
  past its deadline is reported as overdue, and backups keep their own horizon. After
  that, a version can be re-checked only if the publisher still serves the same bytes; a
  URL and a hash don't guarantee that.
- Council data will cover only what each publisher states it publishes
  ([details and sources](docs/data-sources.md)):

  | Council | Publisher's statement |
  | --- | --- |
  | Leeds | All transactions; some details redacted for commercial or data-protection reasons |
  | Camden | Transactions over £500 |
  | Kent | Invoices and credits over £250 net of VAT; excludes payments relating to children and vulnerable adults; original payments without later corrections. **Not used until reuse terms are confirmed.** |

  So the common £500 view isn't complete or like-for-like across councils.
- Duplicate candidates are leads, not findings, and there are no labelled duplicates to
  measure precision or recall against. Same-supplier pairs under £500 are counted, not
  flagged. Leeds references identify single lines, so the reference rules don't run on
  Leeds data. A month's candidates stay incomplete until the later months that can hold
  its partners and credits are published.
- The project has only historical published data, with no live payment system. Detection's
  size limits are declared design assumptions with a safe refusal beyond each, not
  capacities proven under load ([declared limits](docs/evidence/detect-full-size-local.md#declared-limits)).
- At full size, publishing a month's candidates held its period locks for 2.002 s, just
  over the 2.0 s objective. An import or normalization of those months at that moment
  could time out and roll back safely. Jobs run one at a time locally; publication time
  and lock contention will be measured again before any hosted or concurrent operation.

## Documentation

- [Architecture overview](docs/architecture.md)
- [Architecture decision records](docs/adr/)
- [Domain contracts](docs/domain-contracts.md)
- [Data model, roles and row-level security](docs/data-model.md)
- [Data sources and licences](docs/data-sources.md)
- [Security model: sign-in, tenants, sessions and permissions](docs/security-model.md)
- [CI evidence: database foundation](docs/evidence/ci-spa-03.md)
- [CI evidence: sign-in and authorization](docs/evidence/ci-spa-04.md)
- [CI evidence: background work](docs/evidence/ci-spa-05.md)
- [CI evidence: council ingestion](docs/evidence/ci-spa-06.md)
- [CI evidence: payment normalization](docs/evidence/ci-spa-07.md)
- [CI evidence: supplier resolution](docs/evidence/ci-spa-08.md)
- [CI evidence: duplicate candidates](docs/evidence/ci-spa-09.md)
- [Local evidence: one real Leeds month through ingestion](docs/evidence/ingest-leeds-2026-09.md)
- [Local evidence: one real Leeds month normalized](docs/evidence/normalize-leeds-2026-09.md)
- [Local evidence: two real Leeds months resolved into suppliers](docs/evidence/resolve-leeds-2026-08-09.md)
- [Local evidence: duplicate detection at full historical size](docs/evidence/detect-full-size-local.md)

## License

[MIT](LICENSE) for this repository's code and documentation. Third-party data keeps its
own licence; see [docs/data-sources.md](docs/data-sources.md).
