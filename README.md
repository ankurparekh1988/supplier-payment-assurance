# Supplier Payment Assurance

**Code calculates, AI explains, people decide.**

[![ci](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml)
![Python 3.12](https://img.shields.io/badge/Python-3.12-1b2a41)
![PostgreSQL 16](https://img.shields.io/badge/PostgreSQL-16-1b2a41)
[![License: MIT](https://img.shields.io/badge/license-MIT-8a6a1f)](LICENSE)

Supplier Payment Assurance finds likely duplicate supplier payments in published UK
council spending data, turns them into review cases with an exact potential exposure, and
lets a payment-assurance analyst decide each one. An AI investigation drafts the case
file, and the model never writes a number: it picks typed claims, and the server checks
each one against the evidence and writes the sentence itself.

> **Status:** the pipeline, review screen, spend ledger, AI investigation and its evaluation
> scoring are built. A hosted run on synthetic data produced a live AI draft that matched the
> case's records, for about US$0.003, and the evaluation's three synthetic cases each drafted
> correctly on their one live run. Supplier identity from Companies House and sanctions
> screening of suppliers and of linked companies' officers and PSCs are built and have run
> locally on real data; invoice holds and MCP are planned.
> [What's built](#implementation-status)

### Why it's different

- **The model can't make up a figure.** Typed claims are checked against the exact
  evidence the model was shown; every value in the draft is written by the server.
- **The agent reads with the analyst's own rights.** Case-scoped, read-only views, under
  the requester's live, locked permissions, never a service account's.
- **Reconciles to the source file exactly.** 19,043 real Leeds payments normalized,
  0 rejected, total matching the published file
  ([evidence](docs/evidence/normalize-leeds-2026-09.md#compared-with-the-independent-format-check-same-bytes)).
- **Isolation enforced by the database.** Forced row-level security, tested as each real
  login: the worker saw 0 rows of another tenant
  ([evidence](docs/evidence/resolve-leeds-2026-08-09.md#tenants-stay-apart)).

*Brackenford Assurance is a fictional vendor; councils are data sources, not customers.
No real payment is ever executed or blocked.*

![Recovery queue for a representative demo organisation: potential exposure, cases to review, months checked and evidence status, a search and filters on one line, and the case list](docs/media/review-queue.png)

![A case: a full-width summary, the member payments with their filters beside the decision form, and tabs for flags, decision history, linked cases and the AI investigation](docs/media/review-case.png)

*Local run on synthetic records. Severity is a triage rank, not the size of the loss:
same-supplier matches under £5,000 with no matching reference rank Low.*

## Who uses what, and when

| Stage | Who | Role | What they do | Status |
| --- | --- | --- | --- | --- |
| After payment | Payment assurance (recovery or counter-fraud) | `assurance_analyst` | Reviews duplicate cases and records each decision | API run hosted; review screen deployed |
| Sanctions review | Compliance | `compliance_reviewer` | Reviews screening cases and records the outcome compliance reached | Tested offline |
| Administration | The organisation's IT administrator | `admin` | Reads the audit log and recovers the organisation's own background work | API deployed; member management planned |

Planned: AP clerk and approver (invoice holds), auditor (read-only evidence).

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
  W --> AI["Azure OpenAI and AI services<br/>via a spend ledger<br/>(called on synthetic data)"]
  W --> CH["Companies House<br/>(on demand)"]
  W --> UKSL["UK Sanctions List<br/>(downloaded file, loaded on demand)"]
  classDef planned stroke-dasharray: 5 5
  class MCP planned
```

Dashed components are planned. It's one modular monolith: the API, jobs and workers share a
domain layer with no I/O, and only adapters talk to outside services. Every request takes
its tenant from the user's server-side membership, and forced row-level security enforces
the same boundary in the database. Model output never decides anything.
[Architecture overview](docs/architecture.md) and [decision records](docs/adr/).

## How it works

1. **Ingest:** import one council month, with its hash, licence and coverage statement.
2. **Normalize:** turn every record into one payment or one coded rejection.
3. **Resolve suppliers:** group payments by a frozen, versioned name rule.
4. **Detect duplicates:** compare every month that could hold an earlier copy or a credit.
5. **Review cases:** group related pairs into one case, which an analyst decides.

[Pipeline diagram and each step in detail](docs/data-model.md#from-a-council-file-to-a-decision).

## The review screen

The analyst's workspace; every figure comes from the API. It is included in the deployed
image, except the newer AI investigation tab. Its hosted browser check hasn't been run.

- **Queue:** search by case ID or supplier, filter, and see the open potential exposure.
- **Case:** a summary, then payments, flags, decisions and linked cases beside the decision.
- **Decision:** a reason code on the version shown, with a Microsoft step-up when the last
  sign-in is over 15 minutes old. Conflicts and retries never record it twice.
- **AI investigation:** request one and follow its state. A draft is labelled as
  AI-generated, shown to the council's analysts, and links each cited fact to its evidence.

## AI investigation

```mermaid
flowchart LR
  A[Analyst requests] --> S[Safety screening<br/>and redaction] --> B[Spend reserved<br/>before the call]
  B --> M[Model picks<br/>typed claims] --> V[Server checks every claim<br/>and writes the draft] --> D[Analyst decides]
```

The runner, database reads, metered adapters and citation validator run in CI with a scripted
model. In a hosted run on a synthetic duplicate pair, the live model's draft judged it a possible
duplicate, with each claim checked against the case's records: four metered calls, US$0.0027
and about 71 seconds from request to draft, mostly the worker starting. Live AI is one setting,
off by default, and a spending switch turns runs on and off.

| Payment citations | Claims correct | Planted instruction | Cost per case | Request to draft |
| --- | --- | --- | --- | --- |
| 30 of 30 | 19 of 19 | ignored in 1 of 1; not refused | US$0.0022–0.0027 | 58–84 s |

Measured on 29 December on the hosted app: three frozen synthetic cases, one live run each,
all three drafts passing the scorer, US$0.0074 in total. The safety screen passed the planted
instruction as clean text; the model ignored it. A second analyst in the same council saw the
same draft each time. Three runs are a sample, not a rate; the scrubbed captures are replayed
in CI.

## Data boundary

- **Real data:** historical supplier-payment files published by UK councils under the
  Open Government Licence v3.0. Leeds months are ingested and normalized locally; Kent's
  monthly CSV, also under OGL v3.0, is planned. Contains public sector information
  licensed under the Open Government Licence v3.0. No live or private council data is used.
- **Synthetic data:** invoices and demo records are generated and labelled as synthetic
  in the app. Invoice OCR is tested on synthetic invoices and the public FATURA dataset.
- **AI processing:** case data sent to the model is limited to the case being
  investigated; a published supplier name stays local, shown only as a reference. The
  model (GPT-5.4 mini) runs on Azure OpenAI Global Standard (UK South resource), so
  processing may occur outside the UK; Microsoft does not use prompts or outputs to train
  its models. Mixed or unknown cases are refused before sending, and no published case has
  been sent yet ([ADR 0020](docs/adr/0020-model-input-synthetic-or-open-licensed-published-data.md), [DPIA](docs/dpia.md)).
- **Personal data:** published files can include sole traders' names. The project makes
  no decision about any person and contacts no one. It is designed around UK GDPR
  principles and handles no special category data (such as health data).
- **No endorsement:** councils are data sources, not customers or endorsers.

## Implementation status

*Implemented (tested offline)* has run only in tests; *Deployed* is in Azure (UK South); *Run
hosted* has been exercised there, on synthetic data; *Measured* has recorded figures.

| Capability | Status |
| --- | --- |
| Service shell, health checks and typed domain contracts ([contracts](docs/domain-contracts.md)) | **Run hosted** |
| Least-privilege roles, forced row-level security per tenant, append-only audit ([data model](docs/data-model.md)) | **Run hosted** |
| Entra sign-in, tenant from live membership, idle sessions with step-up ([security model](docs/security-model.md)) | **Run hosted** |
| Background work: signed messages, fenced leases, recovery sweep, poison handling | **Run hosted** with a smoke event; investigations run as background tasks |
| Council ingestion, normalization and supplier resolution (Leeds) | **Run hosted** on synthetic months; **Measured** locally on real ones |
| Duplicate detection across months, with credit handling and sealed evidence | **Run hosted** on synthetic months; **Measured** locally on synthetic data at the design cap |
| Review cases and audited human decisions | API **Run hosted**; review screen **Deployed**, hosted browser check not run |
| Supplier identity from Companies House: on-demand search, operator-confirmed links, company status on each payment date | **Implemented (tested offline)**, replaying scrubbed real responses; **Measured** locally on 10 real Leeds suppliers (Sep 2026): 51 requests, all answered; no automatic links, because every search reported 5,279 to 10,000 results and stopped at five pages; all 10 left for a person as ambiguous |
| AI safety boundary: Prompt Shields, redaction, wrapped untrusted text ([security model](docs/security-model.md#untrusted-text-and-ai-services)) | **Run hosted** on synthetic data |
| AI spend ledger: reserve before sending, send at most once ([architecture](docs/architecture.md#spend-ledger-implemented-tested-offline)) | **Run hosted**, with a daily snapshot |
| Investigation requests: one at a time per tenant, in priority order | **Run hosted**; requests may be deferred when disabled or over budget. |
| AI investigation: delegated reads, typed claims, citation validator, server-written draft and its case-page tab (ADRs [0017](docs/adr/0017-delegated-agent-reads.md), [0018](docs/adr/0018-sealed-evidence-and-model-visible-citations.md), [0019](docs/adr/0019-typed-case-file-draft.md)) | **Implemented (tested offline)**, for synthetic and published-licence cases ([ADR 0020](docs/adr/0020-model-input-synthetic-or-open-licensed-published-data.md)); earlier versions called the real model in hosted runs, with no draft accepted yet |
| Opening and closing the hosted database, with backup and verified restore ([deployment](docs/deployment.md)) | Opening **Run hosted**; closing, backup and restore **Implemented (tested offline)** |
| Azure infrastructure from Terraform, with one deploy workflow and a teardown ([deployment](docs/deployment.md)) | **Run hosted**: deploy and smoke test pass ([evidence](docs/evidence/hosted-cp1.md)) |
| Azure OpenAI and safety-service accounts, with data access granted only to the worker ([deployment](docs/deployment.md#ai-control-plane-spa-39-cp)) | **Deployed**; the app uses fakes unless live AI is set |
| AI evaluation: three frozen synthetic cases (supported facts, conflicting and missing evidence, an instruction planted in a supplier name), an offline scorer and replayed fixtures | **Run hosted**; measured once, results above |
| Direct sanctions screening: UK Sanctions List XML verified against its published schema, versions with no rollback, every supplier spelling scored against every listed name, restricted cases ([ADR 0010](docs/adr/0010-uk-sanctions-list-ingested-as-xml.md)) | **Measured** locally on 30 Dec 2026, with that day's list (6,478 entries) against Leeds suppliers (Sep 2026): 4,248 suppliers in 40 s, 50 with possible matches (80 cases), none strong, none cleared; all 80 cases stay open, with no decision recorded. A frozen set of 22 planted matches and 12 non-matches found 21 and raised no false hit |
| Officer and PSC screening for linked companies | **Measured** locally on 30 Dec 2026 against the same list and month: a person linked all 5 exact-name companies found among 40 suppliers searched; all 5 registers read complete and no officer or PSC matched; a second run added nothing. The other 847 company suppliers aren't linked yet (812 unverified, 35 with several candidates), so their officers and PSCs are not screened and stay pending. Replays offline from the scrubbed capture |
| Compliance review screen: Strong and Possible queues, the evidence, Confirmed or False positive with a comment, one decision per case version | **Implemented (tested offline)** with synthetic cases |
| Invoice holds before payment, anomaly detection, retrieval over council rules, auditor evidence export, read-only MCP server | **Planned** |

## Performance and scalability

Recorded on one laptop with local PostgreSQL 16; these aren't hosted throughput.

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/stats-dark.svg">
  <img alt="On synthetic design-cap data, 1.1 million payments read by one duplicate detection across 11 monthly versions, and 4,900 planted duplicate pairs found exactly with 494,330 comparisons; 19,043 real Leeds payments normalized with 0 rejected and a total that matches the file exactly; 0 rows of another tenant seen by the worker login, with the same real Leeds months in both tenants" src="docs/media/stats-light.svg">
</picture>

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="docs/media/stage-timings-dark.svg">
  <img alt="Seconds per month version, real Leeds month (19,043 records) then synthetic design-cap file (100,000 records, slowest run). Staging: 0.75 s and 3.1 s. Normalization: 0.91 s and 6.12 s. Supplier resolution: 0.49 s and 0.82 s, the typical cap workload with 5,000 new suppliers" src="docs/media/stage-timings-light.svg">
</picture>

- **A missed target:** at the 100,000-record design cap every transaction stays inside its
  10-second deadline, but normalization's slowest run, 6.12 s, misses its 6-second target.

Duplicate detection at the design cap: 11 monthly versions of 100,000 synthetic payments
([evidence](docs/evidence/detect-full-size-local.md)).

| Measure | Result |
| --- | ---: |
| Whole detection job | 38.0 s |
| Reading the 11 versions | 24.5 s |
| Publication, one transaction | 2.02 s |
| Period locks held by publication (objective under 2.0 s) | **2.002 s**, see [limitations](#limitations-and-trade-offs) |
| Peak worker memory | 1.21 GiB |

## Engineering highlights and design decisions

- **The database checks the work, not just the code.** Normalization, resolution, detection
  and case builds end with it recounting what was written and refusing any difference.
- **Evidence is immutable and pinned.** Updates and deletes are refused even for the table
  owner, and a run stops being served as current when any month it read changes.
- **Background work is fenced, not trusted.** Each write repeats the lease owner and
  generation, so a stalled worker can't commit over its successor. A lost commit is read
  back and confirmed, never replayed blindly.
- **An independent oracle.** Duplicate detection is checked against a brute-force version of
  the written rule. It found a real defect before review.
- **Refusals are outcomes.** Over a cap or with a month pending, a job writes nothing and
  says why; nothing is silently truncated.

## Security and quality

- **Tenant isolation as each real login.** Every database test connects as the role that
  really runs the code, and every table, policy and grant is compared with the live catalog.
- **The agent borrows the analyst's rights.** Each read locks the requester's live
  memberships, then switches to a read-only role that can see only three case-scoped views.
  A revoked right stops the next read ([ADR 0017](docs/adr/0017-delegated-agent-reads.md)).
- **Sign-in fails closed.** Only this API's access tokens pass, and a session starts only
  from a fresh, nonce-bound sign-in ([security model](docs/security-model.md#trust-boundaries)).

Every pull request runs the same gates
([latest results](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/workflows/ci.yml?query=branch%3Amain)).
Counts are from [the CI run on `7c4dede`](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/51832673242):

- **Tests:** 3,597 Python tests, 1,144 of them integration cases on PostgreSQL 16 and
  Azurite, plus 145 web unit tests. A skipped Python test fails the run.
- **Review screen:** 108 browser tests drive the built UI against the real API as each role.
- **Code and migrations:** Ruff, strict mypy and import contracts; each migration upgrades,
  downgrades and upgrades again to an identical catalog.
- **Supply chain:** dependency audits, a full-history secret scan, and an image gate that
  fails on any fixable HIGH or CRITICAL finding.
- **Smoke:** the built image migrates a fresh database and survives a database outage.

## Limitations and trade-offs

- The hosted environment and the demo use synthetic records, labelled as such on screen; real Leeds months are local only.
- Live AI quality comes from four synthetic cases, one run each: a sample, not a rate. The planted instruction was ignored by the model, not caught by the safety screen.
- Duplicate detection hasn't run on real months; its candidates are leads, with no labelled duplicates to score against.
- Size limits are [declared assumptions](docs/evidence/detect-full-size-local.md#declared-limits) with safe refusals, not capacities proven under load.
- Hosted checks are functional, on the smallest tiers: a cold start takes about 24 s, and no production readiness is claimed.
- At the design cap, publication held its period locks for 2.002 s against a 2.0-second objective, so run one local job at a time.
- Stale planner statistics stop a job before it writes, until the owner runs `maintain` ([why](docs/data-model.md#stale-planner-statistics), [how](docs/operations.md#council-data)).
- Councils publish different things, so totals aren't like-for-like ([coverage](docs/data-sources.md#what-each-council-says-its-data-covers)).
- Staged records can be read for at most 168 hours; a later re-check needs the publisher to serve the same bytes.
- The review screen has no phone or tablet layout, and auditors can't read cases yet.
- Company status on a payment date comes from incorporation and dissolution dates only, because that is the evidence Companies House gives for free. Missing dates show as unknown, a current status is never applied to a past date, and a supplier links to a company only when a person confirms it or a complete search finds exactly one active company with the same current name. Companies House name searches report thousands of results, so in the local run no search was complete and every supplier waited for a person.
- Point-in-time sanctions snapshot (UK Sanctions List as published on 30 December 2026) and on-demand company checks. No continuous monitoring, since hosted resources are stopped after demos. Sanctions screening matches names only, corroborated for a listed entity by company number or postcode. A name given by initials alone (the frozen set's one miss) can fall below the threshold. A single word must match a whole listed name, because a word inside a longer name scored 100 (118 of 121 perfect scores on the first Leeds run); that cut matches from 197 to 80. The project doesn't decide whether a possible match is real: that needs identifiers the published data lacks, the documents themselves and other sources, which is compliance and legal work; the review screen only records the outcome they reach. Officer and PSC checks read each linked company's register once per run; a corporate officer or PSC agrees only by registration number, because the lists give no registered office, and nationality is compared as written, so a country name and a nationality don't agree.

## Getting started

Prerequisites: Docker, [uv](https://docs.astral.sh/uv/), and Node 22.12 or later for UI
development.

```bash
cp .env.example .env              # then choose the three passwords it lists
docker compose up --build         # PostgreSQL, role setup, migrations, then the API
uv sync --locked                  # Python environment from the lockfile
uv run --locked pytest            # unit and architecture tests
```

Open <http://127.0.0.1:8000>. This default run shows only a status screen saying sign-in isn't
set up; to sign in, use the [dev server](docs/operations.md#signing-in-locally).
[Operations](docs/operations.md) also covers tests, background jobs and importing council data.

## Documentation

- [Architecture](docs/architecture.md), [decision records](docs/adr/) and [domain contracts](docs/domain-contracts.md)
- [Data model](docs/data-model.md) and [data sources](docs/data-sources.md)
- [Security model](docs/security-model.md) and [data protection impact assessment](docs/dpia.md)
- [Deployment](docs/deployment.md) and [operations](docs/operations.md)
- [Evidence index](docs/evidence/README.md): every CI, local and hosted evidence page

## License

[MIT](LICENSE) for this repository's code and documentation. Third-party data keeps its
own licence; see [docs/data-sources.md](docs/data-sources.md).
