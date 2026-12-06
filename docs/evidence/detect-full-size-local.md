# Local evidence: duplicate detection at full historical size

One exploratory measurement of duplicate detection on a local PostgreSQL 16 database,
with a synthetic workload as large as the rule's read scope allows. It was a single
attempt on one machine, not a benchmark. It shows correctness and cost at that size, not
production capacity.

## The workload and the machine

- **Data.** Synthetic, in the Leeds layout, for two tenants on one database:
  - **Target tenant:** 11 published versions of 100,000 payments each (1.1 million rows),
    5,000 suppliers and 4,900 planted duplicate pairs.
  - **Co-tenant:** 10 versions (1 million rows), already detected, to show that nothing
    crosses tenants.

  Eleven versions is the most one detection can read for Leeds, and 100,000 records is
  the ingest limit per file: about five times the real Leeds month imported locally
  (19,043 records).
- **What ran.** One detection of the target's latest version: the product's real worker
  job, as the worker's database role, with the ordinary transaction, statement and lock
  limits.
- **Revision.** `f51a1b4`.
- **Machine.** A Windows 11 laptop (Intel i7-11800H, 16 GB RAM), with PostgreSQL 16
  (`pgvector/pgvector:pg16`) in Docker Desktop and no container memory limit. About
  5.6 GB of host memory was free when the run started.

## Results

| Measure | Value |
| --- | ---: |
| Detection, whole job | 38.0 s |
| Reading the 11 versions | 24.5 s |
| Publication, one transaction | 2.02 s |
| Period locks held by publication | **2.002 s** (objective: under 2.0 s) |
| Peak worker memory | 1.21 GiB |
| Rows read; exact verifications; flags | 1,100,000; 494,330; 4,900 |

**Correctness:** every check passed.
- **Publication:** one run with one seal, its 11 slots and its one audit event.
- **Flags:** exactly the 4,900 planted pairs, each matched by identity, and no reversal
  rows.
- **Tenant isolation:**
  - no stored reference points outside its own tenant, checked before and after
    detection;
  - the co-tenant's rows are unchanged.

**Earlier work at the same size:**
- **Build:** all 21 versions (2.1 million rows) were ingested, normalized and resolved in
  688.5 s.
- **Retention:** the prune then deleted the 2.1 million staged rows in three bounded runs
  (5.3, 4.9 and 2.2 s).
- **Refusals:** three small workloads built to exceed the flag, candidate-bucket and
  reversal-row caps were each refused with nothing published, in three separate runs.

## Known limitation: publication lock time at full size

**What happened.** Publication holds each month's period lock from the first lock to the
commit. During that time it:
- rechecks the snapshot;
- writes the run and its 4,900 flags;
- has the database prove the seal.

At this size that took **2.002 s**, just over the 2.0 s objective. The publication
committed and its evidence is exact; no timeout was hit.

**Why it matters.** While those locks are held, an import or normalization of the same
months waits, up to its 2 s lock timeout. With a hold this long, such a writer could time
out. It would fail safely: it rolls back, writes nothing partial, and can be run again.

**Status.**
- The project runs these jobs one at a time locally, so no such writer exists today.
- The 2.0 s objective and every timeout stay as they are.
- Before any hosted or concurrent operation, publication time and lock contention will be
  measured again on the provisioned configuration. A hosted environment isn't assumed to
  be faster.

The likely correction is to do less work while the locks are held: prepare and prove the
evidence first, then keep only the recheck, the insert and the seal under the locks. It
isn't implemented.

## What this doesn't show

- **Real data.** The project has only historical published data. There is no live
  payment system or live data volume to test against.
- **Concurrency and hosting.** Nothing here ran concurrently, and nothing on hosted
  infrastructure.
- **Later revisions.** The measurement used `f51a1b4`. Later commits on the same change
  correct the shared-key reference rule and add tests and documentation. That rule
  doesn't run for Leeds, whose references identify single lines, and neither the rule's
  fingerprint nor the publication path changed. The later revisions weren't measured
  again.

## Declared limits

These are design assumptions, each with a source and a stated behaviour beyond it, not
capacities proven by load tests. The real Leeds month imported locally (19,043 records)
is well inside them.

| Limit | Value | Source | Beyond it |
| --- | ---: | --- | --- |
| Records per file | 100,000 | Ingest limit; historical Leeds files fit within it | Ingest refuses the file |
| Versions read per detection | 11 | Leeds dates payments up to 92 days before publication, plus the duplicate and credit windows | `SCOPE_EXCEEDED` |
| Target references sharing one variant | 64 | Historical: the largest seen is under 5 | `CANDIDATE_OVERFLOW`, nothing published |
| Flags per run | 10,000 | About twice the roughly 5,000 expected for a full file | `CAPACITY_EXCEEDED`, nothing published |
| Credit rows per run | 20,000 | Design margin | `CAPACITY_EXCEEDED`, nothing published |
| Rows read | 1,100,000 | 11 versions × 100,000 | `CAPACITY_EXCEEDED`, nothing published |
| Verifications; variants; variant characters; alias edges; credit probes | 1,000,000; 5,000,000; 200,000,000; 100,000; 3,000,000 | Design margins | Refused, nothing published |
| Detection computation budget (the in-memory matching, not the whole job) | 120 s | Design margin | Refused, nothing published |
| Transaction, statement and lock limits | 10 s, 2 s, 2 s | Existing product limits | Unchanged |
