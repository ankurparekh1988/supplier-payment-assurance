# CI evidence: review cases and decisions

These results are copied from the job logs of
[CI run 47746057816](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/47746057816),
which tested revision `00eb458` on GitHub Actions (`ubuntu-24.04`, 2026-12-07). Nothing
here is estimated. Later documentation-only commits are covered by their own CI runs.

No CI job contacts Data Mill North: every file is synthetic in the Leeds layout. The case
build hasn't been timed on real Leeds months.

| Gate | Result |
| --- | --- |
| Python tests | 1988 passed, none skipped |
| Integration (PostgreSQL 16 and Azurite) | 648 tests, each database test as a real login role with a random password per run. 85 are for review cases, plus migration and catalog checks |
| Review cases, unit | 67 tests: grouping against a brute-force oracle, reversal statuses (including the property test against detection's own decision), exact exposure, lineage, plan packing, caps, the aggregate, the build use case and the decision order |
| Static checks | Ruff, strict mypy (162 source files), 4 of 4 import contracts kept |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check, build and `npm audit` pass (0 vulnerabilities) |
| Secret scan | Self-test passes; full history, no leaks |
| Image vulnerability gate | No fixable HIGH or CRITICAL findings |
| Image, informational | 47 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Migrations apply; the API connects as `spa_app`; outage and recovery; browser checks pass |

## What the case tests establish

- **Grouping and exposure.**
  - Pairs that share payments form one case per family.
  - A suppressed pair connects a case but never creates one.
  - Potential exposure is `(n − 1 − m) × amount` in exact decimal, above £1 trillion included.
  - A member's credit status comes from its own run, and a missing reversal row is never read as "no credit".
- **The database proves each revision.**
  - A revision can't commit without its seal, and nothing joins it afterwards.
  - Forged counts, amounts, roles, credits or flag copies are refused.
  - A new case's status must match its revision.
- **Builds are fenced and sealed.**
  - Only the newest open build writes, and every batch receipt recomputes its rows.
  - The seal checks every planned batch, the cases' actual state, that no payment is in two cases of one family, and that every month read is still current.
  - A build that stops part-way is completed by the next generation.
- **Decisions bind to the case as it stands.**
  - A decision is refused at a historical version, revision or build, by another person, as an orphan, or with a status its code doesn't name.
  - A re-sent request returns the first result; a reused key is a conflict.
  - Two decisions at once: one wins.
  - A lock wait past the limit is `retry_later`, not a server error.
- **Reads.** A malformed list or page cursor is a 422 before any query runs, and a payment's decided history is read only one past its limit.
- **Access.**
  - Members read, and only analysts decide, with a fresh sign-in.
  - Auditors get 403 and the currency function returns them nothing.
  - Another tenant's case is 404.
- **Stale statistics.** Vacuumed and maintained builds seal exactly. Left unmaintained, a build either seals or times out on a revision seal; that batch then rolls back whole (no cases, receipt or audit events) and the build stays unsealed.
