# CI evidence: payment normalization

These results are copied from the job logs of
[CI run 47025777588](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/47025777588),
which tested revision `7056534` on GitHub Actions (`ubuntu-24.04`, 2026-12-03). Nothing
here is estimated. Later documentation-only commits are covered by their own CI runs.

No CI job contacts Data Mill North: every file is synthetic in the Leeds layout. One
real month was normalized locally; see the [local evidence](normalize-leeds-2026-09.md).

| Gate | Result |
| --- | --- |
| Python tests | 1542 passed, none skipped |
| Integration (PostgreSQL 16 and Azurite) | 494 tests, each database test as a real login role with a random password per run; 85 of them for normalization, plus new migration and catalog checks |
| Normalization, unit | 118 tests: the Leeds mapping (every rejection code and its precedence, rounding, bounds, date shapes, names and redaction markers, a generated one-outcome-per-record property), the use case's refusals and lost-commit handling, and the job's wiring; plus 36 for the shared council parsing |
| Static checks | Ruff, strict mypy (129 source files), 4 of 4 import contracts kept |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check and build pass |
| Secret scan | Self-test passes; full history (47 commits), no leaks |
| Image vulnerability gate | No fixable HIGH or CRITICAL findings |
| Image, informational | 53 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Migrations (through `0005`) apply; the API connects as `spa_app`; outage and recovery; browser checks pass |

## What the normalization tests establish

- **One outcome per record:** every staged record becomes exactly one payment or one
  rejection, by record and line; credits, zero, amounts below £500, blank and redacted
  names, repeated references and dates outside the month are payments; values are kept
  as published apart from trimming and half-even rounding to the penny.
- **The database proves it:** outcomes written directly as the worker are refused when
  an ordinal or line is wrong with the right count, a record has two outcomes or none,
  the counts are forged, the month differs, or the version belongs to another tenant;
  a rejection names only a field its code allows, and a code that needs a field can't
  leave it empty;
  outcomes never commit without their version's verification, can't be added after it,
  and can't be changed, deleted or truncated.
- **All or nothing:** an audit failure leaves no payments, no rejections and the version
  staged; expired, deleted-unverified and incomplete staging are refused; an
  unreviewed redaction-like name stops the version.
- **Deadlines and concurrency:** a deadline that passes during the lock wait, the read
  or classification normalizes nothing; two normalizations at once give one result; a
  prune waits for the version and never deletes under it; a lost commit is settled by
  re-reading the version, including after a prune; a second worker transaction writing
  outcomes for the same version waits for the first and is refused once it has
  verified, with payments and rejections in either order.
- **Current version:** the latest successful observation decides it, in the order runs
  finished; a file that reverts makes the earlier version current again; a later failure
  changes nothing; an unverified latest version is pending, never an older one.
- **Who reads payments:** members and the worker see the tenant's payments; an auditor
  sees exactly the engagement period, inclusive, and nothing without a complete
  engagement covering payments; other tenants see nothing; the app login can't write
  payments or read rejections, the views or the ingestion tables.
- **Migrations:** `0004` to `0005` and back gives the identical catalog, including the
  restored manifest guard; `0005` refuses runs it can't order and never downgrades a
  populated schema.
- **Logs:** no field value, supplier name or fingerprint appears.
