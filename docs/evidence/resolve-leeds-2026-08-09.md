# Local evidence: two real Leeds months resolved into suppliers

Two real months of Leeds City Council spending (August and September 2026) were each
imported into two demonstration tenants, giving four versions. They were normalized,
then resolved into suppliers on 2026-12-03, in a separate, disposable local database:
its own compose project, volume and credentials. Resolution used the app image built
from this change (revision `d993fa7`) and the `spa_worker` login.

**Aggregates only:** no supplier name, normalized key or hash of either appears here.
CI never fetches these files; it uses synthetic files in the same layout.

Source: "Council spending", (c) Leeds City Council, 2026,
<https://datamillnorth.org/dataset/council-spending-2gpp0>. This information is licensed
under the terms of the Open Government Licence.

## The files

| Month | Resource | SHA-256 | Records |
| --- | --- | --- | --- |
| August 2026 | `https://datamillnorth.org/download/2gpp0/396/spending_2026_08.csv` | `bdea4133dde9349298ce1ab10d336a0744d32576bb2146d9a99a5a0961742092` | 21,637 |
| September 2026 | `https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv` | `1ceadb8d88d312bc29064ecbde852e3656ea975154ba5f9035a5add1a608adc2` | 19,043 |

Both files use the `leeds/1` layout. September is the same bytes as the
[normalization evidence](normalize-leeds-2026-09.md). Every record became a payment.
Staging was deleted before resolution, with one deletion audit row per version, and 0
raw rows were left; resolution reads only the normalized payments.

## The rule was fixed before anything was written

The months were normalized without resolving them. A read-only pass then computed every
spelling's `name-norm/1` key in memory and reported counts only. It found:

- no blank keys, keys too long to index, or names with non-Latin letters;
- none of a reviewed list of 47 generic words such as "various", "n/a" and "unknown";
- 61 spellings that join another spelling's key. Each was classified by the first rule
  step that makes it equal: 35 by case, 9 by punctuation, 15 by a legal-form spelling,
  and 2 by `&` against "and". None was left unexplained.

So the placeholder list for `name-norm/1` is empty. The rule's fingerprint was pinned
after that, and resolution refuses to write unless the running rule matches it.

## Resolved

Each version was resolved with `python -m spa.jobs resolve --tenant … --manifest …`,
August before September in each tenant.

| Version | Outcome | New suppliers | New aliases | Write transactions | Resolver time | Peak memory |
| --- | --- | --- | --- | --- | --- | --- |
| Tenant A, August | `RESOLVED` | 4,350 | 4,375 | 1 | 697 ms | 108 MiB |
| Tenant A, September | `RESOLVED` | 2,647 | 2,683 | 1 | 489 ms | 108 MiB |
| Tenant B, August | `RESOLVED` | 4,350 | 4,375 | 1 | 603 ms | 108 MiB |
| Tenant B, September | `RESOLVED` | 2,647 | 2,683 | 1 | 477 ms | 108 MiB |

The times and memory are from the job's own log, in the container. Each version also has
one short transaction that publishes it as complete.

September created only what August didn't already have. The rest of its spellings joined
August's suppliers.

**Resolving again** returned `ALREADY_RESOLVED` for all four versions, and wrote nothing.
Every supplier, key, alias, completion and audit count was the same before and after.

## Payments and suppliers

The table below gives the figures per version. Tenant B's are identical to tenant A's,
because it holds the same files.

| Measure | August | September |
| --- | --- | --- |
| Payments | 21,637 | 19,043 |
| Named, and resolved to a supplier | 19,160 | 17,412 |
| `REDACTED` (`NOT_APPLICABLE`, no supplier) | 2,477 | 1,631 |
| `BLANK` | 0 | 0 |
| Distinct spellings | 4,375 | 4,277 |
| Suppliers referenced | 4,350 | 4,248 |
| Excluded spellings or payments | 0 | 0 |

**Independent recount:** every figure in the database's completion record matches a
separate count taken straight from the version's payments: named, absent, distinct
spellings, and resolved and excluded spellings and payments. The record's rule and
fingerprint are the frozen ones.

| Per tenant, both months | Value |
| --- | --- |
| Distinct spellings (aliases) | 7,058 |
| Suppliers (one per key) | 6,997 |
| Normalized merges: spellings beyond the first in their group | 61 |
| Suppliers with 2, 3, or 4 or more spellings | 50, 4, 1 |
| Aliases that started a supplier / joined an existing one | 7,023 / 35 |
| Exclusions, by reason | none: 0 placeholder, 0 no letter or digit, 0 key too long |
| Spellings kept exact because they contain non-Latin letters | 0 |
| Suppliers paid in both months | 1,601 |
| September payments to a supplier also paid in August | 13,940 |

## Tenants stay apart

Both tenants hold the same files, so all 6,997 keys appear in both. They are still
separate suppliers, one per tenant:

- no supplier id is shared between the tenants;
- no payment points to another tenant's supplier;
- no alias records a first payment from another tenant.

As the `spa_worker` login in tenant B's context, a query that names tenant A's versions
or suppliers returns 0 rows, while B's own August version returns all 21,637 payments.
The reverse gives the same result.

**Coverage:** `month_supplier_coverage` shows all four months as `CURRENT` and resolved
on `name-norm/1`. Each version has exactly one `supplier.resolved` audit row. No audit
row was refused or failed.

## Synthetic timings at the record cap

The whole resolution was timed on synthetic files at the 100,000-record cap: every
write transaction with its commit, plus the completion transaction with its database
recount and audit row.

| Workload | Payments | Distinct names | Starting state |
| --- | --- | --- | --- |
| Worst case | 100,000 | 100,000, each a new supplier, 170 characters long | No suppliers |
| Typical | 100,000 | 5,000 new | No suppliers |
| Populated tenant | 100,000 | 5,000: 4,500 already known, 500 new | 24 resolved months for each of two tenants, 10,000 suppliers |

**Method:** a fixed sequence of nine runs, three per workload, done once with nothing
re-run. Each run was a fresh process on a fresh copy of a prepared database. Every run's
result was checked against the generator's expected suppliers, aliases and payment
links.

| Workload | Slowest of 3 | Target | Slowest transaction |
| --- | --- | --- | --- |
| Worst case | 15.58 s | 20 s | 0.91 s |
| Typical | 0.82 s | 2 s | 0.57 s |
| Populated tenant | 0.50 s | 2 s | 0.24 s |

Every transaction stays under 2 seconds, well inside the 10-second deadline, and the
2-second statement and lock limits are unchanged.

**History of the worst case:** the target for the worst case was first 6 seconds, and
the first measurement took 27.9 s. About half of that was computing keys in Python and
half was database writes, so either half alone missed it. A table-driven path for
plain-ASCII names cut the key computation from about 17 s to about 4 s of CPU, giving
the times above. It's tested to give exactly the keys of the general path. The database
writes, about 11 s of SQL across 20 short transactions, are unchanged: reaching 6 s
would need a large write-path change. The target for one worst-case version was then set
at 20 seconds, and the other targets stayed at 2 seconds.

**Reading payments with their suppliers:** one tenant and one version of 100,000
payments, read through `payment_supplier` as the worker under the 2-second limit, at
revision `b2af623`:

| Version | Distinct names | Database (`EXPLAIN ANALYZE`) | Plain read, fetching every row |
| --- | --- | --- | --- |
| Worst case | 100,000 | 1.38 s | 1.32 s |
| Populated tenant (24 months of history) | 5,000 | 0.25 s | 0.33 s |

`EXPLAIN ANALYZE` adds its own timing overhead, so the plain read can be the faster
figure. Each read returned exactly the expected supplier for every payment, and another tenant
saw none of them. The view looks up each payment's alias, key and supplier one at a
time. That keeps a read linear when table statistics are stale, but it costs more on
the worst case: before that change, with fresh statistics, the same read took
0.46–0.55 s. One statement over the populated tenant's whole history (25 months)
exceeded the 2-second statement limit, so readers take one version at a time (see the
[data model](../data-model.md#suppliers)).

**Known limitation:** if `payment` statistics are stale in a particular way (gathered
while the table held only rows from a rolled-back write), writing a chunk of a version
can read the tenant's payments once per name and exceed the 2-second statement limit.
The chunk then rolls back, the version stays `PENDING`, and the job exits with an
error; once the statistics are refreshed, an explicit retry completes it. The measured
workloads above don't hit this state. It isn't fixed yet, and it's due to be fixed
before any hosted deployment.

These are local figures on one machine, not a hosted measurement.
