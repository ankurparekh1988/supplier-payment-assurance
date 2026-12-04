# CI evidence: supplier resolution

These results are copied from the job logs of
[CI run 47320830500](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/47320830500),
which tested revision `817704b` on GitHub Actions (`ubuntu-24.04`, 2026-12-04). Nothing
here is estimated. Later documentation-only commits are covered by their own CI runs.

No CI job contacts Data Mill North: every file is synthetic in the Leeds layout. Two real
months were resolved locally; see the [local evidence](resolve-leeds-2026-08-09.md).

| Gate | Result |
| --- | --- |
| Python tests | 1740 passed, none skipped |
| Integration (PostgreSQL 16 and Azurite) | 534 tests, each database test as a real login role with a random password per run. 34 are for supplier resolution, plus migration and catalog checks. All 82 tests that need the queue ran against Azurite |
| Supplier resolution, unit | 129 tests for the name rule: frozen golden keys, merges and hard negatives, every branch and exclusion, the byte bound, the fingerprint, and the ASCII path against the general path. 29 for the resolver's use case |
| Static checks | Ruff, strict mypy (136 source files), 4 of 4 import contracts kept |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check, build and `npm audit` pass (0 vulnerabilities) |
| Secret scan | Self-test passes; full history (60 commits), no leaks |
| Image vulnerability gate | No fixable HIGH or CRITICAL findings (OpenSSL is upgraded past two fixes the base image doesn't have yet) |
| Image, informational | 47 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Migrations (through `0006`) apply; the API connects as `spa_app`; outage and recovery; browser checks pass |

## What the supplier tests establish

- **The rule.** Every frozen golden key is reproduced exactly:
  - case, punctuation, apostrophes, Latin diacritics, `&` and legal-form spellings share
    a key;
  - legal forms, qualifiers, digits and symbols stay apart;
  - a name with a non-Latin letter keeps its marks and never pools with the Latin branch;
  - a name with no letter or digit, or a key over 1,000 bytes, gets no key.

  The fast ASCII path gives the general path's key for every one- and two-character
  ASCII string and for generated and targeted names. Any change to the rule, its lists or
  the Unicode database changes the fingerprint and refuses before writing.
- **Grouping.** A month resolves into name groupings and publishes once. The same
  spelling in two tenants is two suppliers. Two versions creating the same keys at once
  share one supplier per key. A spelling already known stays `PENDING` in a new version
  until that version is published. A version with no payments at all, or with every
  record rejected, publishes zero counts. A superseded version leaves the supplier view,
  and shows its own suppliers again when it becomes current.
- **The database proves it.** These are refused:
  - an alias without a named payment carrying exactly its spelling;
  - a key without an alias;
  - a key without its supplier;
  - a supplier for an excluded key;
  - a completion for an unverified version, or with forged counts.

  Every supplier table refuses updates, deletes and truncation.
- **Failure and concurrency.**
  - An unverified version, an unfrozen rule or a suspended tenant writes nothing.
  - A tenant suspended or a window closed between chunks stops the next write; the
    committed chunks stay, and a rerun completes.
  - An audit failure leaves the version pending, and a rerun publishes it.
  - A lost chunk or completion commit is confirmed against everything it wrote, or
    stops without replaying. A partial or different stored mapping is never accepted.
  - A completion counts as published only when it's read back with the frozen rule's
    fingerprint: on a repeat run, after a lost commit, and when another run published
    first (which must have the same counts). Missing or unreadable is never success, and
    the database refuses any other fingerprint.
  - The same version resolved twice at once publishes once. A writer waiting on another
    transaction's key inserts it if that transaction rolls back, and joins it if it
    commits.
  - A prune and a resolution of the same version don't wait on each other.
- **Plans under stale statistics.** With statistics taken while the tables were empty,
  each lookup is executed in the role that really runs it, with custom and generic
  plans: key and alias lookups probe their full key and read one row, the completion
  recount reads each table once with no nested loop, and a pinned read of the supplier
  view probes each supplier table once per payment on its full key.
- **Who reads suppliers.** Only the worker: the registry's grants and policies are
  compared with the live catalog. The `payment_supplier` view's comment states the
  one-version-at-a-time read rule.
- **Migrations:** `0005` to `0006` and back gives the identical catalog. A row in any
  supplier table refuses the downgrade.
- **Logs:** no supplier name or key appears; refusals are outcomes with counts only.
