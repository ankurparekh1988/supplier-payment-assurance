# CI evidence: duplicate candidates

These results are copied from the job logs of
[CI run 47655658146](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/47655658146),
which tested revision `4186826` on GitHub Actions (`ubuntu-24.04`, 2026-12-06). Nothing
here is estimated. Later documentation-only commits are covered by their own CI runs.

No CI job contacts Data Mill North: every file is synthetic in the Leeds layout. The
full-size measurement was local; see the [local evidence](detect-full-size-local.md).

| Gate | Result |
| --- | --- |
| Python tests | 1803 passed, none skipped |
| Integration (PostgreSQL 16 and Azurite) | 560 tests, each database test as a real login role with a random password per run. 52 are for duplicate detection, plus migration and catalog checks |
| Duplicate detection, unit | 28 tests: reference formatting and swaps, the near-alias rule, the £500 floor, ownership, credits and reversal states, the read scope, caps, the evidence digest, and the algorithm against an independent brute-force oracle (300 generated cases for each reference policy) |
| Static checks | Ruff, strict mypy (143 source files), 4 of 4 import contracts kept |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check, build and `npm audit` pass (0 vulnerabilities) |
| Secret scan | Self-test passes; full history, no leaks |
| Image vulnerability gate | No fixable HIGH or CRITICAL findings |
| Image, informational | 47 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Migrations apply; the API connects as `spa_app`; outage and recovery; browser checks pass |

## What the duplicate tests establish

- **The rule.**
  - Each rule pairs a payment with its nearest earlier match, and the independent oracle
    agrees on every generated case.
  - A reference that matches both after formatting and by one swap pairs only with the
    nearer payment.
  - A swap never moves a digit, and references are checked up to 64 characters.
  - Same-supplier pairs under £500 are counted, never flagged.
  - Leeds runs no reference rule.
- **Across months.**
  - A pair dated 31 August and 1 September is found once, by the later payment's month.
  - A payment published in a later month's file is found by the right owner.
  - At most 11 Leeds versions are read, derived from the calendar.
- **Credits.**
  - A credit suppresses a pair only when it matches one payment uniquely and every month
    that could hold a competitor was read.
  - Contested, incomplete and ambiguous credits never suppress.
  - Credits from another supplier, of another amount, or outside the window change
    nothing.
  - With every month a credit depends on resolved, the database stores a matched credit
    with no pair, a credit matched to the original while its copy stays a candidate, and
    two pairs suppressed through one matched later payment. Each publishes once, with its
    seal and one audit.
- **The seal.** These are refused:
  - a run that commits without its seal, including an empty one or with constraints
    forced to run immediately;
  - a premature or forged seal;
  - a row added to a sealed run, in the same transaction or later;
  - a pair or credit row that doesn't match its payments.

  An audit failure publishes nothing, and a rerun then publishes.
- **Currency.**
  - A new version anywhere in scope makes a run stale, so it's never served, and
    re-detection replaces it while history is kept.
  - A version change before publication writes nothing.
  - Returning to an earlier version reuses its run.
- **Concurrency and failure.**
  - Two detections of one target publish once, with one audit.
  - A lost commit is read back, and one that never committed is reported as unknown.
  - Refusals (capacity, unfrozen rule, unsupported source, not ready) are distinct
    outcomes that write nothing.
  - The backlog continues past a refusal and reports where to resume.
- **Writes under stale statistics.**
  - **Vacuumed-empty statistics:** publication is exact within the ordinary limits. The
    guards' row checks and the native key checks read a bounded number of rows under
    custom and generic plans.
  - **Statistics over dead rows only:** publication is either exact or fails safely, with
    a statement timeout on the pair insert and nothing published. A success is checked
    pair by pair and credit by credit. This is the known
    limitation described in the [data model](../data-model.md#duplicate-candidates).
  - **The same state after `VACUUM (ANALYZE)` of detection's tables by their owner:** it
    must publish exactly within every limit and plan bound.
- **Migrations:** `0006` to `0007` and back gives the identical catalog, and a duplicate
  row refuses the downgrade.
- **Logs:** a failing database test prints its fixtures without role passwords.
