# CI evidence: sign-in, sessions, permissions and membership locking

These results are copied from the job logs of
[CI run 46627069406](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/46627069406),
which tested revision `cd1c769` on GitHub Actions (`ubuntu-24.04`, 2026-12-01). Nothing here
is estimated. Later documentation-only commits are covered by their own CI runs.

Tokens in these tests are signed with locally generated keys. They prove the server's
rules, not the real Microsoft Entra sign-in flow, which is checked separately and hasn't
been done yet.

| Gate | Result |
| --- | --- |
| Python tests | 766 passed, none skipped |
| Database integration (PostgreSQL 16) | 218 tests, each run as a real login role with a random password per run. By area: sign-in and sessions 42, isolation 37, conformance 31, constraints 21, migrations 20, bootstrap 17, audit 17, template behaviour 17, context 8, provisioning 8 |
| Token verifier | 72 unit tests: each rejection rule, each required claim, and the key cache (refresh limit, single fetch under concurrency, rotation, expiry, outage) |
| Permission matrix | Every role × permission pair, checked against an independently written expected table |
| Static checks | Ruff, strict mypy, 4 of 4 import contracts kept (PyJWT confined to adapters) |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check and build pass; `npm audit --audit-level=high`: 0 vulnerabilities |
| Secret scan | Self-test passes; full history (15 commits), no leaks |
| Image vulnerability gate | Trivy 0.76.2: no fixable HIGH or CRITICAL findings |
| Image, informational | 53 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Sign-in routes return 503 when sign-in isn't configured; the API holds only its own settings and connects as `spa_app`; outage and recovery; browser checks pass |

## What the sign-in tests establish

- **Tenants:**
  - A foreign, unknown or malformed `X-Tenant` returns 404.
  - Several tenants without a header returns 400.
  - Someone with no membership, or the same oid in another directory, gets 403.
  - Subjects or roles supplied in headers, query parameters or the body are ignored.
- **Sessions:**
  - Without a session, a request returns 401 `reauth_required`.
  - A challenge needs no session.
  - After 15 minutes idle, neither the same token nor the same proof revives the session. Only a strictly newer sign-in renews it.
  - A token issued before the latest sign-in can't use the session.
  - Refused requests don't extend it.
- **Step-up proofs:**
  - Proofs that are stale, from the future, or issued before the challenge are refused.
  - So are proofs with the wrong nonce, sign-in session, audience or subject, and the challenge stays unused.
  - Superseded or expired challenges fail.
  - Four concurrent completions produce exactly one session and one audit record.
  - A failed audit write leaves no session behind.
  - If the membership is revoked before completion, the step-up is refused.
- **Sensitive actions:**
  - They need a sign-in within 15 minutes; otherwise the API returns `step_up_required` with `insufficient_user_authentication`.
  - A role without the permission gets 403.
- **Locking:**
  - A revocation waits for a reader holding the lock.
  - A reader that starts after an uncommitted revocation waits for it, then sees the revocation.
  - The API's login can't change memberships, and other people's or tenants' rows are never locked.
  - Only the API's login may call the function.
- **Audit read:**
  - Admins only.
  - Stable pages with no duplicates; another tenant's events never appear; fields are bounded.
- **Record classes:**
  - Unknown, mixed-case, empty and null classes are rejected.
  - The migration fails if an existing engagement holds an unknown class.
  - Each migration revision downgrades to an identical previous catalog.
