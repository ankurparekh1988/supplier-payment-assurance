# Local evidence: one real Leeds month through ingestion

One real month of Leeds City Council spending (September 2026) was imported on
2026-12-02 by the operator-triggered job, in the local `docker compose` stack (the
app image, PostgreSQL 16, the `spa_worker` login). Fetched from Data Mill North on the
operator's machine. **Aggregates only:** no row, field value or supplier name from the
file is reproduced here or anywhere in this repository. CI never fetches the file; it
uses synthetic files in the same layout.

Source: "Council spending", (c) Leeds City Council, 2026,
<https://datamillnorth.org/dataset/council-spending-2gpp0>. This information is licensed
under the terms of the Open Government Licence.

## The manifest

| Field | Value |
| --- | --- |
| Resource | "September 2026", `https://datamillnorth.org/download/2gpp0/jg3/spending_2026_09.csv` |
| Licence, as checked in the catalogue | `license_title` "Open Government Licence v3"; publisher "Leeds City Council" |
| Publisher's statement (recorded on the manifest) | "we will now be publishing ALL transactions (note; areas may be redacted as they may be commercially sensitive or there may be data protection issues)" |
| Bytes | 4,817,756 |
| SHA-256 | `1ceadb8d88d312bc29064ecbde852e3656ea975154ba5f9035a5add1a608adc2` |
| HTTP validators | strong ETag `"e222252213a2724a451ef2f18efdcc47-1"`; Last-Modified `2026-10-29T11:59:35.000Z` |
| Encoding | Windows-1252 (not valid UTF-8) |
| Header fingerprint (trimmed and as published) | `8554c26936cb0b41c826f4db3bd7493927470c13c416d7e2db9a9a55c3971a11` (the same: no header name needed trimming) |
| Adapter | `leeds/1` |
| Records read / staged | 19,043 / 19,043; every record has the pinned 15 fields |
| Staged until | `staged_at` + 168 hours (2026-12-02 00:57 UTC → 2026-12-09 00:57 UTC) |

These bytes are identical to the format check made on 2026-11-30 before any code was
written (same SHA-256, 19,043 records, Windows-1252): the file hasn't been republished.

## The runs

| Run | Request | Outcome |
| --- | --- | --- |
| 1 | `--force-fetch` (unconditional) | `STAGED_NEW_VERSION`, version 1, 19,043 rows, staging transaction 827 ms |
| 2 | default (conditional: `If-None-Match` with the strong ETag run 1 observed) | HTTP 304 → `NOT_MODIFIED`, pointing at version 1; nothing staged, no deadline renewed |
| 3 | `--force-fetch` again | HTTP 200, same SHA-256 → `SAME_VERSION` (version 1); nothing staged |

A 304 and a same-hash download are recorded differently: only the second checked the
bytes. One audit row (`source.version_staged`) was written, for the one new version.

## Time and memory

A full new-version run of this month (the same file, staged for a second local tenant
so that it was new there):

| Measure | Value |
| --- | --- |
| Staging transaction (manifest, 19,043 rows, audit and run outcome, one commit) | 747 ms; 827 ms in run 1 |
| Peak resident memory of the whole job process (`ru_maxrss`, Linux container) | 162,504 KiB (about 159 MiB), including the interpreter and libraries |

Synthetic files on the same machine, through the same code: 35,000 records staged in
1.4 s, and 100,000 records at the 32 MiB body cap in 3.8 s. That measurement set the
record bound at 100,000 per file, inside the 10-second transaction deadline.

These runs used the first implementation (`6b42ed9`). The later corrections added a
database guard on every raw-row insert and now insert each batch of 1,000 rows as one
statement. Re-measured on the same machine with synthetic files (three runs each):
20,000 records in 0.54 to 0.57 s, 35,000 in 0.89 to 0.91 s, and 100,000 records
(30.2 MB) in 2.6 to 3.1 s. The real month wasn't imported again: its staging stays as
it is, and its 168-hour deadline isn't renewed.

## Commands

```bash
docker compose run --rm jobs ingest leeds --tenant <uuid> --period 2026-09 --force-fetch
docker compose run --rm jobs ingest leeds --tenant <uuid> --period 2026-09
```

The tenant is a local, synthetic id created for this run.
