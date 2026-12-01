# CI evidence: database roles, row-level security, outbox metadata and audit

Results copied from the job logs of
[CI run 46559120403](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/46559120403)
on tested revision `eab9277` (GitHub Actions, `ubuntu-24.04`, 2026-12-01). Nothing here
is estimated. Later documentation-only commits are covered by their own CI runs.

| Gate | Result |
| --- | --- |
| Python tests | 537 passed, none skipped (a skipped test fails the run when integration is required) |
| Database integration (PostgreSQL 16) | 174 tests, each run as a real login role with a random per-run password, on a cluster the suite first confirms is disposable: isolation 37, conformance 31, constraints 21, bootstrap 17, audit 17, template behaviour 17, migrations 18, context 8, provisioning 8 |
| Static checks | Ruff, strict mypy, 4 of 4 import contracts kept |
| Python dependency audit | pip-audit `--strict` against OSV over every locked package: no known vulnerabilities |
| Web | Lint, type check and build pass; `npm audit --audit-level=high`: 0 vulnerabilities |
| Secret scan | Self-test passes; full history (13 commits), no leaks |
| Image vulnerability gate | Trivy 0.76.2: no fixable HIGH or CRITICAL findings |
| Image, informational | 53 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Role setup and migrations run as one-shot services, then rerun on the existing volume; the API's environment holds only its own settings; it connects as `spa_app` (not superuser, no RLS bypass); outage and recovery; browser checks pass with the database up and down |

## What the database tests establish

- **Unset tenant:** every tenant table returns no rows and refuses inserts, for every
  tenant role including the owner.
- **Cross-tenant:** reads see only the selected tenant; inserts, updates and deletes into
  another tenant are refused or affect nothing; the owner can't move a row between
  tenants.
- **Dispatcher:** reads outbox metadata in every tenant; any other column, any other
  table and the bootstrap function are refused; it can change only the publication
  columns and the poison marker.
- **Bootstrap:** only the token subject's active memberships, matched on oid and
  directory; nothing for missing, empty or foreign settings; an error, not data, for a
  malformed one; refused to the dispatcher, scanner, agent role and `PUBLIC`.
- **Pooled connections:** on the same physical connection, no setting survives a commit,
  rollback or cancelled statement; after a task cancelled mid-query, and after an
  invalidated connection is replaced, the next checkout is clean.
- **Membership:** two concurrent `MEMBER` and `AUDITOR` grants for one subject: exactly
  one commits.
- **Audit:** runtime roles can't supply id or time, or update, delete or truncate; the
  owner's update, delete and truncate are refused by triggers on a row it can see.
- **Conformance:** the catalog matches the registry exactly (policies, grants, foreign
  keys, owners, grant options, role memberships, classification roots and dependents),
  and each check is shown to fire on a deliberately broken schema.
- **Migrations:** upgrade, downgrade and upgrade leave an identical catalog; any login
  other than `spa_migrator`, a drifted role, an unexpected membership, a wrongly owned
  object, a grant option, `CREATE` on a schema or the database, `TEMP`, and `PUBLIC`
  default privileges are refused, each through the real migration command.
