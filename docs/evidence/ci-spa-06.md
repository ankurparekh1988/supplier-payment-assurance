# CI evidence: council ingestion

These results are copied from the job logs of
[CI run 46869055890](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/46869055890),
which tested revision `ade284a` (the last review correction) on GitHub Actions
(`ubuntu-24.04`, 2026-12-02). The first implementation, `6b42ed9`, passed in
[run 46784151786](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/46784151786). Nothing here
is estimated. Later documentation-only commits are covered by their own CI runs.

No CI job contacts Data Mill North: the adapter is tested through an in-process HTTP
transport, and every file is synthetic in the Leeds layout. One real month was imported
locally; see the [local evidence](ingest-leeds-2026-09.md).

| Gate | Result |
| --- | --- |
| Python tests | 1292 passed, none skipped |
| Integration (PostgreSQL 16 and Azurite) | 398 tests, each database test as a real login role with a random password per run; 81 of them new for ingestion and staging retention |
| Ingestion, unit | 168 tests (3 of them the earlier exit-status tests): the Leeds adapter (URL and redirect rules, catalogue checks, bounded and complete responses, retries, pacing, the overall budget, conditional requests), strict decoding and CSV structure, the use case's failure and unknown-commit handling, and the job's arguments and settings |
| Static checks | Ruff, strict mypy (119 source files), 4 of 4 import contracts kept (HTTP client confined to adapters) |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check and build pass |
| Secret scan | Self-test passes; full history (34 commits), no leaks |
| Image vulnerability gate | No fixable HIGH or CRITICAL findings |
| Image, informational | 53 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Migrations (through `0004`) apply; the API connects as `spa_app`; outage and recovery; browser checks pass |

## What the ingestion tests establish

- **Versions:** the same bytes twice are one version; changed bytes at the same URL are a
  new version and the old one is untouched; a file that reverts is its earlier version;
  the same bytes for another month or tenant are independent; the same bytes at a new
  URL keep the original URL.
- **Nothing is altered:** credits, amounts below £500, blank and redacted names, quoted
  multi-line values, wrong-width and empty records, and duplicate-looking records are all
  staged exactly as published.
- **All or nothing:** a failing audit insert rolls back the whole month; a commit whose
  outcome is lost is re-read, whether it committed or not, and never recorded as failed.
- **Runs:** a live run is never abandoned; an expired run is, and its late owner stages
  nothing; a run past its deadline stages nothing; a failure never overwrites a success;
  two runs at once give one version for the same bytes and two for different bytes.
- **Conditional requests:** a 304 maps to the observed version and renews nothing; weak,
  missing or other-URL validators are never sent; an unsolicited 304 fails.
- **Schema:** provenance columns, staging time and deadline can't be changed by the
  worker; a finished run can't be changed; deleted staging can't come back; inconsistent
  states and cross-month references are refused; other tenants' rows are invisible.
- **Retention:** verified and expired rows are deleted with distinct dispositions and one
  audit row each; rows within their deadline stay; deletion is bounded and resumes; rows
  are unreadable from their deadline even before deletion.
- **Logs:** a planted supplier name never appears, on success or failure.
- **Validators:** `If-None-Match` goes only to the URL that answered last time, with one
  well-formed strong tag, never to a redirect target; a 304 from elsewhere, with
  another tag, or after any redirect (even A to B to A, or A to A) fails, while a 304
  after a retry of the conditional request counts; a result after the fetch budget is refused even if the transport
  ignored cancellation; malformed URLs, lengths and retry headers fail safely.
- **Deadlines after locks:** a run, 304 or read whose deadline passes while it waits for
  a lock is refused (a held lock, a deadline 400 ms ahead, then released); a 304
  finishes under the same gate, tenant and ownership checks as staging.
- **Lifecycle:** each manifest state carries only its own evidence; verification is
  final and only before the deadline; deletion needs no rows left and an exact count; a
  finished, expired or deleted version gains no rows; a field over 2,000 characters is
  refused by the database even past the parser. Run as the worker login.
- **Cleanup:** a manifest held by another transaction is skipped and the others are
  pruned; an outbox prune failure never stops staging cleanup; both exit non-zero.
