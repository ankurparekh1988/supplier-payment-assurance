# Local evidence: one real Leeds month normalized

The same real month (Leeds City Council spending, September 2026) was imported afresh
and normalized on 2026-12-02 in a separate, clean local database (its own compose
project, volume and credentials) for a demonstration tenant, using the app image built
from this change and the `spa_worker` login. After a correction to the payments
migration the whole proof was repeated in a new database of the same kind, migrated from
empty with the corrected schema (revision `dc37018`); the figures below are from that
run unless a row says otherwise. It was fetched from Data Mill North on the
operator's machine. **Aggregates only:** no row, field value, supplier name, reference
or fingerprint from the file is reproduced here. CI never fetches the file; it uses
synthetic files in the same layout.

Source: "Council spending", (c) Leeds City Council, 2026,
<https://datamillnorth.org/dataset/council-spending-2gpp0>. This information is licensed
under the terms of the Open Government Licence.

## The file

| Field | Value |
| --- | --- |
| Resource | "September 2026", `https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv`; the URL that answered was the same (no redirect) |
| SHA-256 | `1ceadb8d88d312bc29064ecbde852e3656ea975154ba5f9035a5add1a608adc2`, the same bytes as the [ingestion evidence](ingest-leeds-2026-09.md) and the format check made before any code was written |
| Encoding, adapter | Windows-1252; `leeds/1`; every record has the pinned 15 fields |
| Staged | 19,043 records in 440 ms; deadline `staged_at` + 168 hours |

## It stopped for review first, as designed (first run)

No redaction marker was pinned before this run, so the first normalization refused the
whole version: `MAPPING_REVIEW_REQUIRED`, 1,631 redaction-like beneficiary values,
nothing written, the version still `STAGED`. A private, aggregate-only look at those
values found exactly two, both publisher markers rather than names:
`REDACTED PERSONAL DATA` (1,621 records) and `REDACTED COMMERCIAL CONFIDENTIALITY`
(10). Those two were pinned in the mapping and the same staged version was normalized
with the retry command. Any other redaction-like value still stops a version. In the
repeat on the corrected schema both markers were already pinned, so the version was
normalized straight after staging, by the ingest job.

The same look confirmed the card flag is only `Yes` or `No` in this file, so the mapping
keeps it mandatory.

## Normalized

| Measure | Value |
| --- | --- |
| Outcome | `NORMALIZED`: 19,043 payments, 0 rejections (= 19,043 staged), normalizer `leeds-normalizer/1` |
| Transaction | 913 ms, from the locks to the commit (899 ms in the first run) |
| Peak process memory | 163,208 KiB for the one job that staged and normalized, in the container (first run: 163,320 KiB staging, 147,268 KiB normalizing, as separate jobs) |
| Version state | `VERIFIED`, then current for September (`month_current_version`) |
| Audit | `source.version_staged`, `source.normalized` |

## Compared with the independent format check (same bytes)

The format check measured this file with a separate script before any of this code
existed. Every figure it measured is reproduced exactly:

| Measure | Format check | Normalized payments |
| --- | --- | --- |
| Records | 19,043 | 19,043 payments, 0 rejected |
| Total | £60,916,492.39 | £60,916,492.39 (also the exact sum of the staged values) |
| Smallest amount | −£982,410.00 | −£982,410.00 |
| Negative (credits) | 251 | 251 |
| Non-negative, under £500 | 12,947 | 12,947 |
| Non-negative, £500 or more | 5,845 | 5,845 |
| Card payments (`Procurement Card` = Yes) | 9,697 | 9,697 |
| Blank or "redact…" beneficiaries | 1,631 | 1,631 `REDACTED` (both markers) and 0 `BLANK` |
| Unparseable amounts or dates | 0 (lenient parse) | 0 under the strict rules |

Measured here only, without a format-check figure to compare: **5,885 payments of £500
or more either way** (the sign-aware £500 view returns the same 5,885), 40 of them
credits. No amount was published with more than two decimal places, so no rounding
changed any value. Every transaction number is present and distinct. Irrecoverable VAT is
0.00 on every row.

Payment dates run from 1 June to 30 September 2026. All 9,346 non-card payments are
dated September; all 9,697 card payments are dated June to August. They are kept as
published.

## Idempotency and retention

| Step | Outcome |
| --- | --- |
| Import again (conditional request) | `NOT_MODIFIED`; the job confirms the version is normalized; exit 0 |
| Import again with `--force-fetch` | `SAME_VERSION` (same SHA-256); nothing restaged or renormalized; exit 0 |
| Retention run | 19,043 staged rows deleted as `VERIFIED_DELETED`, 26 seconds after staging; one `source.staging_deleted` audit row; 0 raw rows left |
| Normalize again, after deletion | `ALREADY_NORMALIZED`; 19,043 payments and the verification evidence unchanged |

The month's current version stayed the same throughout; the three successful runs hold
observation ordinals 1, 2 and 3. The first run gave the same outcomes for every step.

## Synthetic timings at the record cap

Synthetic files on the same machine, through the same code, timing the whole
normalization transaction including its commit (three runs each). The files are the
worst case for the cap: long text fields up to the 32 MiB file limit, every amount
distinct, 10% rejected for the amount's format and 4% for the date's shape.

| Records | File | Normalization (three runs) | Slowest |
| --- | --- | --- | --- |
| 20,000 | 6.5 MB | 1.15, 1.24, 1.27 s | 1.27 s |
| 35,000 | 11.3 MB | 2.00, 2.00, 2.21 s | 2.21 s |
| 100,000 | 32.4 MB | 5.69, 5.63, 5.99 s | 5.99 s |

Measured on the corrected schema. Before the correction the same files took 5.42, 5.59
and 5.93 s at the cap. The 10-second transaction deadline and the 2-second statement and
lock limits are unchanged. At the cap the slowest run is just under 6 seconds, so about
4 seconds of the deadline is left as headroom; most of the time goes on writing the
payment rows.
These are local figures on one machine, not a hosted measurement.
