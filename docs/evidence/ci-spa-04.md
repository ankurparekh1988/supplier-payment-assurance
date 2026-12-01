# CI evidence: sign-in, sessions, permissions and membership locking

These results are copied from the job logs of
[CI run 46647031689](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/46647031689),
which tested revision `bf38f9f` on GitHub Actions (`ubuntu-24.04`, 2026-12-01). Nothing here
is estimated. Later documentation-only commits are covered by their own CI runs.

Tokens in these tests are signed with locally generated keys. They prove the server's
rules, not the real Microsoft Entra sign-in flow. That flow was checked separately, on a
developer machine, at the same revision ([below](#real-entra-sign-in-local)).

| Gate | Result |
| --- | --- |
| Python tests | 812 passed, none skipped |
| Database integration (PostgreSQL 16) | 227 tests, each run as a real login role with a random password per run. By area: sign-in and sessions 51, isolation 37, conformance 31, constraints 21, migrations 20, bootstrap 17, audit 17, template behaviour 17, context 8, provisioning 8 |
| Token verifier | 93 unit tests: each rejection rule, each required claim, out-of-range times, and the key cache (refresh limit, single fetch under concurrency, rotation, expiry, outage, failure state kept during cooldown, unusable or conflicting keys, a fetch returning past its budget) |
| Request errors | Malformed bodies, JSON, cursors and calendar-edge times return a generic `invalid_request` problem; tests plant a marker and confirm it appears in neither the response nor the log |
| Permission matrix | Every role × permission pair, checked against an independently written expected table |
| Static checks | Ruff, strict mypy, 4 of 4 import contracts kept (PyJWT confined to adapters) |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check and build pass; `npm audit --audit-level=high`: 0 vulnerabilities |
| Secret scan | Self-test passes; full history (20 commits), no leaks |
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
  - A token from a sign-in older than the latest one can't use the session.
  - Refused requests don't extend it.
- **Step-up proofs:**
  - Proofs that are stale, from the future, or issued before the challenge are refused.
  - So are proofs with the wrong nonce, sign-in session, audience or subject, and the challenge stays unused.
  - Superseded or expired challenges fail.
  - Four concurrent completions produce exactly one session, whose two audit entries (session started, step-up completed) are written once.
  - A forced sign-in's new `sid` takes over the session; the earlier sign-in session gains nothing, and a nonce from another tenant, directory or person never completes.
  - Tokens with backdated `iat` (about 300 s, as Entra issues them) use the session; a token from an older sign-in is refused even with a newer `iat`, and a later one never moves the session's freshness or revives it.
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

## Real Entra sign-in (local)

These results come from a developer machine, not CI. Two single-tenant app registrations were used, with the API and harness built from revision `bf38f9f`, through the `web/a9` harness. Only claim presence, yes/no answers and HTTP outcomes were recorded; no token, identifier or timestamp.

| Check | Result |
| --- | --- |
| Real access token accepted by the strict verifier | yes |
| Server nonce returned in the step-up ID token | yes |
| Forced sign-in issued a new `sid`; step-up ID and access tokens agree on it | yes |
| Access and ID `auth_time` equal; both move forward on interactive sign-in | yes |
| `iat` backdated relative to `auth_time` | 300 s |
| Step-up complete | 204 |
| `/me` after step-up, and after a silent token refresh | 200, 200 |
| Silent refresh left the server's fresh sign-in time unchanged | yes |
