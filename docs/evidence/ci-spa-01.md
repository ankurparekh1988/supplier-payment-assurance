# CI evidence: service shell and gates

Results copied from the job logs of
[CI run 46421307736](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/46421307736)
on tested revision `bb820ce` (GitHub Actions, `ubuntu-24.04`, 2026-11-30). Nothing here
is estimated. Later documentation-only commits are covered by their own CI runs.

| Gate | Result |
| --- | --- |
| Secret scan self-test | Run through the production gate script on a throwaway repository: clean history passes; a credential committed and then removed fails the gate (rule `github-pat`, report redacted); a scanner error fails the gate and is not reported as a leak. The planted value is random, generated at run time, and committed only into that temporary repository, never into this project. |
| Secret scan | Full history of the PR merge commit (9 commits), no leaks; shallow clones are refused |
| Python tests | 57 passed: unit, architecture guards, OpenAPI snapshot, and 6 integration tests on PostgreSQL 16 (none skipped) |
| Static checks | Ruff (including Google-style docstrings), strict mypy, 4 of 4 import contracts kept |
| Python dependency audit | pip-audit `--strict` against **OSV** over every locked package: no known vulnerabilities |
| Web | Lint, type check and build pass; `npm audit --audit-level=high`: 0 vulnerabilities |
| Image vulnerability gate | Trivy 0.76.2 (DB updated 2026-11-30): no fixable HIGH or CRITICAL findings |
| Image, informational | 53 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Runs the scanned image itself (image ID checked); non-root user; `/health`, `/ready`, `/openapi.json` and the UI served; unknown paths stay 404; database stopped → `/ready` 503 while `/health` stays 200; database restarted → ready again |
| Browser | Playwright + axe, light and dark themes: 6 tests pass with the database up and 6 with it down; status is announced as text; no accessibility violations detected |

**Database passwords.** The local stack and the application take the password separately
from the URL (`SPA_DATABASE_PASSWORD`), so it is never written into a connection string.
CI generates a random password per run and masks it in logs; for the integration tests
only, it builds a test connection URL from that throwaway value.

## Readiness timing (local, real PostgreSQL)

| Condition | `/ready` | Time |
| --- | --- | --- |
| Database up | 200 | — |
| Database container stopped | 503 | 2.07 s (budget 2 s, plus cooperative cancellation and request overhead) |
| Database restarted | 200 | about 1 s after restart |
