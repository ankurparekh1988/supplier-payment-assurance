# CI evidence: the stale-statistics refusal and the maintenance command

These results are copied from the job logs of
[CI run 47921856877](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/47921856877),
which tested revision `34d1953` on GitHub Actions (`ubuntu-24.04`, 2026-12-07). Nothing
here is estimated. Later documentation-only commits are covered by their own CI runs.

No CI job contacts Data Mill North: every file is synthetic in the Leeds layout.

| Gate | Result |
| --- | --- |
| Python tests | 2041 passed, none skipped |
| Integration (PostgreSQL 16 and Azurite) | 679 tests, each database test as a real login role with a random password per run. 30 are for the statistics check and the maintenance command |
| Jobs and command, unit | 5 new job tests (exit status 3 at every stage, the resolution backlog stopping, no case build after a refusal) and 17 for the command's target checks, arguments and logs |
| Static checks | Ruff, strict mypy (168 source files), 4 of 4 import contracts kept |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check, build and `npm audit` pass (0 vulnerabilities) |
| Secret scan | Self-test passes; full history, no leaks |
| Image vulnerability gate | No fixable HIGH or CRITICAL findings |
| Image, informational | 47 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Migrations apply; the API connects as `spa_app`; outage and recovery; browser checks pass |

## What the tests establish

- **The check covers what each write probes.** Each stage's table list is compared with
  the schema: every foreign-key target of the tables it inserts into, the tables its guard
  functions read, and the base tables of the views it reads. Every listed table must be an
  ordinary table owned by the schema owner. A missing table, a view or a failed catalog
  read is an error, never "ready".
- **Two ways into the refused state, both reproduced.** A table analyzed while it holds
  only dead rows, and a table analyzed while another transaction's insert is still
  uncommitted: the real staging insert, analyzed from another session before it commits,
  leaves `raw_row` with a page and no rows while its 2 rows then commit. Normalization
  refuses and writes nothing; `maintain` and a rerun of the same version recover it.
- **Autovacuum stays off in the test database** for every table the jobs check, set once
  when it is created and asserted before each test, so a background ANALYZE can't put an
  ordinary test into the refused state. Each test takes the statistics it needs.
- **A refusal writes nothing.** For each stage (normalize, resolve, detect, cases), a
  table left in the stale state gives `MAINTENANCE_REQUIRED` and leaves rows and audit
  events unchanged.
- **Committed work stays.**
  - A case build refused after its first batch keeps that batch and its build. After
    maintenance it reports `BUILD_IN_PROGRESS` until the existing deadline passes; the next
    generation then seals with one case per pair.
  - A resolution refused after its first chunk keeps it, and the version resolves exactly
    once maintained.
- **Jobs stop.** A refusal exits with status 3 at every stage; the resolution backlog
  stops at the first refusal, including one from its chained detection, and no case build
  follows.
- **Stale-statistics tests.** Each creates its own dead-row state and asserts it before
  the run. Unmaintained, the write is refused. Maintained and vacuumed, it publishes
  exactly, within the limits, with the same bounded-read plan checks as before.
- **The maintenance command.**
  - It vacuums and analyzes each stage's tables, accepts each only when its manual
    counters advanced with no warning, and reads every table again at the end.
  - Before any connection exists, it refuses a configuration that could reach another
    endpoint: URL query parameters (which can replace the host and port, several hosts
    included), another driver, an omitted port, a target that isn't loopback or has no
    valid port, and the same database name on another port.
  - It refuses, before any vacuum, a target that isn't configured, another database, the
    worker login, another schema head, a table the owner doesn't hold, and a connected
    application login.
  - Its final readback must return exactly the relations it checked, each once.
  - A warning, unadvanced counters, a lock wait or the overall deadline each fail it
    and stop before the next table.
  - With an older snapshot open, the dead rows can't be removed, so the command fails,
    and the normalization job, run while the snapshot is held, refuses and writes
    nothing. Once the snapshot ends, the command succeeds and the same version
    normalizes.
