# Security model: sign-in, tenants, sessions and permissions

This page describes how the API authenticates and authorizes a request today. Business
features that use these checks (cases, invoice holds, screening, exports) arrive later
and call the same functions.

> **Verification status.** Everything below is covered by tests against real PostgreSQL 16, using
> tokens signed with locally generated keys. Three local runs against a real Microsoft Entra
> sign-in showed that real access tokens pass the verifier and the nonce comes back in the
> ID token. They also showed two provider behaviours that shaped the rules below:
>
> - Entra starts a new sign-in session (`sid`) on a forced sign-in.
> - Entra backdates `iat` and `nbf` by about five minutes.
>
> A final local run at revision `bf38f9f` then passed the complete flow against real Entra:
> step-up completed, the session served requests, and after a silent token refresh it kept
> its server-recorded fresh sign-in time.

## Trust boundaries

```mermaid
flowchart TB
  subgraph Untrusted
    B[Browser and MCP clients]
    D[Council files, PDFs,<br/>third-party text]
    M[Model output]
  end
  subgraph Trusted enforcement
    T[Entra token validation<br/>+ server-side membership<br/>implemented]
    A[Use-case authorization<br/>permission matrix implemented]
    R[(PostgreSQL forced RLS<br/>implemented)]
    V[Citation validator<br/>tested offline]
    L[Spend ledger<br/>deployed]
  end
  B --> T --> A --> R
  D -->|screened, delimited| M
  M -->|tool calls via fixed templates| A
  M -->|draft| V
  A -->|every metered call| L
```

## Request path

```mermaid
sequenceDiagram
  participant C as Client
  participant A as API
  participant K as Entra signing keys
  participant D as PostgreSQL (spa_app)
  C->>A: Authorization: Bearer <access token>, X-Tenant (optional)
  A->>K: keys for the token's directory (cached; never inside a transaction)
  A->>A: verify signature and claims
  A->>D: begin; subject-only context; auth.my_memberships()
  A->>D: tenant context from the chosen membership
  A->>D: touch the session (idle check) in one UPDATE
  A->>A: permission check; fresh sign-in for sensitive actions
  A->>D: use case; commit (a refusal rolls everything back)
```

## Access tokens

The API accepts only **delegated v2 access tokens issued to this API**.

| Check | Rule |
| --- | --- |
| Algorithm | `RS256` only; `none`, HMAC and other algorithms are refused |
| Signing key | Fetched only from the fixed `login.microsoftonline.com/{tid}` authority for an allow-listed directory. Token headers that name a key URL (`jku`, `x5u`) or embed a key (`jwk`, `x5c`) are ignored |
| Required claims | `iss`, `aud`, `exp`, `nbf`, `iat`, `ver`, `tid`, `oid`, `sid`, `scp`, `azp`, `auth_time` (configured as an optional claim on the API registration). All are required explicitly, because PyJWT on its own only validates claims that are present |
| Issuer and directory | `iss` is the v2 issuer of an allow-listed directory, and `tid` matches it |
| Audience | Exactly the API's client id |
| Scope and client | `scp` contains `access_as_user` as a whole word; `azp` is the web client |
| Token type | `ver` is `2.0`. Tokens marked app-only (`idtyp` = `app`) are refused, and so are tokens without `scp` |
| Times | `exp`, `nbf` and `iat` must be integers, with 60 s leeway, and `iat` can't be more than 60 s in the future; all three must fall before the year 2100 |
| Identifiers | `oid` and `tid` must be canonical lower-case UUIDs; `sid` must be a bounded token |
| Size | At most 16 KB, checked before parsing |

**Signing keys:**
- Keys are cached per directory for an hour.
- An unknown key id triggers at most one refresh per directory every five minutes. Concurrent requests share that one fetch.
- A fetch has a 2-second budget, a 64 KB and 20-key cap, and doesn't follow redirects.
- If keys can't be fetched, the API returns 503 (`service_unavailable`), never 401. Until the next fetch is allowed, an unknown key id still gets 503 after a failed fetch and 401 after a successful one, and keys from the last good fetch keep working.
- A key document with no usable RSA signing key, a key id published twice with different keys, or a key published for another directory's issuer is not used.
- A random key id can't make the API fetch repeatedly.

**Identity comes only from the verified token.** No header, query parameter or body can name a subject or a role.

The person's identifier (`oid`, `tid`, `sid`) stays internal: it isn't returned by the API and isn't logged. Logs and audit records carry a keyed pseudonym instead: HMAC-SHA256 over the directory and object id, with a server key of at least 32 bytes. Rotating that key breaks pseudonym continuity with earlier records.

## Choosing a tenant

1. `auth.my_memberships()` returns the subject's live memberships, matched on both `oid` and directory.
2. Tenant selection:
   - If `X-Tenant` is sent, it must name one of those tenants. An unknown, foreign or malformed value gets **404**, so a tenant's existence isn't revealed.
   - With exactly one tenant, no header is needed.
   - With several tenants and no header, the API returns **400** `tenant_required`.
   - A verified person with no live membership gets **403**.
3. The transaction's security context is set from the chosen memberships:
   - an auditor gets their engagement's period and record classes;
   - only a compliance reviewer gets the screening permission.

## Sessions and fresh sign-in

**Session key.** A session belongs to one sign-in session (`sid`) of one person in one tenant. It lives in `spa.user_session`, and every time comes from the database clock.

**Idle timeout.** A request extends the session only if it was used within the idle limit: 15 minutes unless `SPA_SESSION_IDLE_MINUTES` sets 1 to 60. `/me` reports the limit so the web page follows the same value. There is no absolute session lifetime: an active person stays signed in. One `UPDATE` both checks and extends it. A refused or failed request rolls back, so it doesn't extend the session.

**Creating or renewing a session.** Only a completed sign-in that carried a server nonce creates or renews a session; an ordinary request never does.
1. The server issues the nonce, in one of two ways:
   - **Signing in:** `POST /api/v1/sign-in/nonce` needs no token, because nobody has signed in yet. The nonce holds its own time and an HMAC signature under a labelled use of `SPA_PSEUDONYM_KEY`, lives ten minutes, and nothing is stored. So one trip to Microsoft both signs the person in and starts the session. The nonce names no tenant, so its proof is accepted only from a person with a live membership in exactly one: with several, the answer is `tenant_required`, whatever `X-Tenant` says, and each tenant's session needs its own challenge.
   - **A fresh sign-in for a decision:** `POST /api/v1/step-up/challenge` needs a valid access token and a live membership. The rest of this step is about this challenge.
   - It returns a 256-bit random nonce once.
   - Only the nonce's SHA-256 hash is stored, bound to the person and tenant (and recorded against the sign-in session that asked for it).
   - The challenge expires after five minutes. A new challenge replaces the previous one.
2. The client signs in interactively with that nonce, then posts the resulting **ID token** to `POST /api/v1/step-up/complete`, along with a valid access token. The ID token is checked by a separate verifier:
   - audience is the web client, not the API;
   - same person, same sign-in session (`sid`) and same `auth_time` as the access token sent with it, so both tokens come from one sign-in;
   - its nonce is a live sign-in nonce of this server, or, hashed, equals a live, unused challenge for that person and tenant;
   - `auth_time` is no more than five minutes old, no more than 60 s in the future, no more than 60 s before the nonce was issued, and strictly newer than the session's last fresh sign-in.
   Entra gives a forced sign-in a new `sid`, so the challenge may name the earlier one. The session is then started under the new `sid`, and the audit entry records `new_sign_in_session`. The earlier sign-in session gains nothing: its tokens carry the old `sid`, and if it already had a live session, that session keeps only its own earlier freshness and idle limit. It isn't revoked either: this isn't a global sign-out.
3. In one transaction, the API locks the person's membership, consumes the challenge (if there was one), starts or renews the session, and writes `session.started` or `session.renewed` plus `step_up.completed` to the audit log. If any step fails, none of it happens.

**Replay protection:**
- A sign-in nonce isn't stored, so it isn't what makes a proof single-use. That comes from the session: it only starts or renews from an `auth_time` strictly newer than its last. With only one tenant's session to start, the same proof never works twice, even sent at the same moment.
- Session rows are never deleted. An expired session keeps its last fresh sign-in time, so replaying the same proof can't revive it.
- An access token whose `auth_time` is older than the session's latest fresh sign-in can't use the session. The two provider markers are compared exactly, with no tolerance.
  - **Why `auth_time` and not `iat`:** Entra backdates `iat` by about five minutes, so `iat` can't tell an earlier token from a new one.
  - **Freshness is unaffected:** a later `auth_time` on an access token never moves the session's freshness and never revives an expired session.
- **Residual risk:** this isn't per-token replay protection. Any token from the same sign-in (the same `sid` and `auth_time`), including a stolen one, stays usable until it expires (the identity provider's token lifetime) while the session is live.

**Sensitive actions** need a fresh sign-in within the last 15 minutes. Otherwise the API returns 401 `step_up_required` with `WWW-Authenticate: Bearer error="insufficient_user_authentication"`. Access-token `auth_time` isn't trusted for this: the API relies only on its own step-up record, set from the nonce-bound ID token. Access-token `auth_time` serves only the replay check above.

## Membership locking

A sensitive action calls `auth.lock_my_membership()`. The function:
- takes no arguments; the subject and the selected tenant come from the transaction's verified context;
- runs as `SECURITY DEFINER`, owned by the `NOLOGIN` `spa_auth_owner`, with a pinned `search_path`;
- may be executed only by `spa_app`, and by `spa_worker` to recheck the person a task acts for;
- returns the person's live membership rows in the selected tenant and locks them `FOR SHARE` until the request's transaction ends.

**Revocation:**
- A revocation that starts while the lock is held waits until the request finishes.
- A request that starts after an uncommitted revocation waits for it, then sees the row as revoked, and is refused.
- Both orders are tested with real logins.

**Why a function, not a direct grant.** `FOR SHARE` needs an `UPDATE` privilege. Giving `spa_app` direct `UPDATE` on `membership` would let it revoke or restore memberships, so only the function's owner holds `UPDATE (revoked_at)`. Its policy is scoped to the exact person, directory and tenant, with `WITH CHECK (false)`, so not even the owner can change a row through it.

## Permissions

`spa.app.authz.require()` is the only place a permission is decided. The matrix is immutable:

| Permission | AP clerk | AP approver | Assurance analyst | Compliance reviewer | Auditor | Admin |
| --- | :-: | :-: | :-: | :-: | :-: | :-: |
| `case.read` | | ✓ | ✓ | ✓ | ✓ (engagement) | |
| `case.decide` (sensitive) | | | ✓ | | | |
| `invoice.register` | ✓ | | | | | |
| `invoice.read` | ✓ | ✓ | ✓ | | ✓ (engagement) | |
| `hold.decide` (sensitive) | | ✓ | | | | |
| `screening.read` | | | | ✓ | | |
| `screening.decide` (sensitive) | | | | ✓ | | |
| `investigation.request` | | | ✓ | ✓ | | |
| `evidence.export` (sensitive) | | | | | ✓ (engagement) | |
| `audit.read` | | | | | | ✓ |
| `membership.manage` (sensitive) | | | | | | ✓ |
| `outbox.recover` (sensitive) | | | | | | ✓ |

- **Auditors** are read-only. An export is a read-derived artifact, not a change. An auditor's rows are limited to their engagement's period and record classes by row-level security.
- **Admins** see no business data.
- **Several member roles** give the union of their permissions.
- **Fail-closed cases:**
  - an unknown role is refused;
  - an auditor holding more than one engagement in a tenant is refused rather than given merged scopes.

**Engagement record classes** are limited to `payment`, `supplier`, `flag`, `case`, `invoice`, `decision` and `evidence`. The limit is enforced by a database `CHECK` and mirrored by a Python enum. A new class arrives with the feature that needs it.

## The browser

The built UI is served by the API container with its own headers; API responses never get
them. The content security policy allows only same-origin scripts, styles and requests,
plus requests to Microsoft sign-in, and no frames: signing in, which also starts the session, is one full-page redirect, and a decision's fresh sign-in is a pop-up that must be the same account. Each page gets a
fresh style nonce for Material UI's styles. Tokens stay in session storage, per tab.
A read refused because the session ended returns the person to "Your session has ended"
to sign in again. That happens after the idle limit, or in a tab whose tokens predate a
newer sign-in in another tab. Moving the mouse, typing, scrolling or touching counts as
activity: the page passes it on to the server as a keep-alive (`GET /me`), at most once a
minute. The tab doesn't wait for a click: once the idle limit passes with no answered
request and no input, the page and its data are replaced by that screen. Only requests
that touch the session count as answers: a step-up challenge, which the server issues
without one, doesn't keep a still page open. While an investigation is queued or running, its tab
checks every three seconds for at most five minutes, which delays the idle limit by no more
than that. A page restored from the browser's
back-forward cache shows nothing until `/me` confirms the session again. After signing
in, the person starts at the case list and chooses where to go.
Once `/me` answers, the page pins its account and tenant: every later request, including
step-up and decision retries, sends that tenant as `X-Tenant`, and is sent only while the
same account is signed in. A pending decision carries the epoch, account and tenant it
was made in and is never sent or completed outside them. If the account changes, or the
pinned tenant no longer answers (the membership moved), the page and its data close with
"Your account or organisation changed"; only a deliberate sign-in opens the new one. The server never silently serves another tenant to an open page.
`Referrer-Policy: no-referrer` and `X-Content-Type-Options: nosniff` apply to every
file. Auditors get no case views yet: the API refuses them until auditor access is built.

## API

| Route | Needs | Returns |
| --- | --- | --- |
| `GET /api/v1/me` | session | Tenant and its display name, roles, their permissions, engagement, last fresh sign-in; no personal names or person identifiers |
| `GET /api/v1/cases/summary` | session, `case.read` | The tenant's evidence state, months checked, case counts, and potential exposure in total and by each case's current status |
| `GET /api/v1/cases` | session, `case.read` | A page of cases; status, family, severity and data-source filters; `q` matches a case ID or its start, or part of a supplier name, across all of them; pages by `cursor`, or by `offset` with a `total` |
| `GET /api/v1/cases/{id}`, `/{id}/members`, `/{id}/flags`, `/{id}/links` | session, `case.read` | A case with its suppliers, data sources and provenance; its evidence rows by cursor |
| `POST /api/v1/cases/{id}/decisions` | session, `case.decide`, fresh sign-in, `Idempotency-Key` | One decision on the version and revision seen; the same key replays it; a moved case is a conflict |
| `POST /api/v1/cases/{id}/investigation` | session, `investigation.request`, `Idempotency-Key` | Queues an investigation of a case the person can see (202); the same key replays it; while one is queued or running it is a conflict |
| `GET /api/v1/cases/{id}/investigation` | session, `case.read` | The case's investigation state, run number and a safe reason code; never that the case was investigated. Auditors are refused. The AI-generated draft is returned to any colleague in the same council who holds `investigation.request`, for the current run only and while the case hasn't changed since; the database policy returns only published drafts, within the reader's tenant and classification. The requester's delegated evidence reads are unchanged |
| `POST /api/v1/sign-in/nonce` | nothing | The nonce a sign-in carries; `Cache-Control: no-store` |
| `POST /api/v1/step-up/challenge` | token, membership | Nonce, once; `Cache-Control: no-store` |
| `POST /api/v1/step-up/complete` | token, membership, an ID token carrying either nonce | 204 |
| `GET /api/v1/audit-events` | session, `audit.read` | The tenant's audit metadata, oldest first; pass the last event's `occurred_at` (ISO 8601 with an offset) and `id` for the next page; `limit` 1–100 |
| `POST /api/v1/outbox/{id}/replay` | session, `outbox.recover`, fresh sign-in | Replays a `DEAD` or `POISONED` task as a new generation; the body names the generation seen and a reason code |
| `POST /api/v1/outbox/{id}/fail` | session, `outbox.recover`, fresh sign-in | Records one failure on a stuck, unleased task; the body names the counts and lease generation seen and a reason code |

**Errors** are RFC 9457 `application/problem+json` with a stable `code`:

| Status | `code` | When |
| --- | --- | --- |
| 400 | `tenant_required` | Several tenants, no `X-Tenant` |
| 422 | `invalid_request` | Malformed body, query or header: the input is never echoed or logged |
| 401 | `unauthenticated` | No valid access token, or a failed step-up proof |
| 401 | `reauth_required` | No live session |
| 401 | `step_up_required` | Sensitive action without a recent fresh sign-in |
| 403 | `forbidden` | Not permitted |
| 404 | `not_found` | Unknown, foreign or malformed tenant, or a task outside the selected tenant |
| 409 | `conflict` | The task isn't in the state or generation the request names |
| 503 | `service_unavailable` | Signing keys unavailable, or sign-in not configured |

Every `/api/` response carries `Cache-Control: no-store`. Each code has one generic title. The specific reason goes only to the server log, never to the client. Library error text is never shown.

## Background work

- **Queue messages are signed wake-ups.** Each names one outbox row and its replay
  generation, with an HMAC-SHA256 over a fixed canonical form (`SPA_ENVELOPE_KEY`). The
  worker checks size, encoding, every field and the signature before it touches
  tenant data, then loads the row under the message's tenant and compares every field.
  The row, not the message, decides what runs.
- **Rejected messages.** A malformed, unsigned or unmatched message goes to the server
  log only (a fixed reason and a hash of the message): its claimed tenant isn't trusted
  to choose an audit log. A correctly signed message that contradicts its row is
  audited in the row's own tenant.
- **The person behind a task is checked again.** A task stores the person as oid and
  directory. Before preparing and again inside the final transaction, the worker locks
  their live memberships with the same lock function and recomputes the permission. A
  revoked or unauthorized person ends the task as `DONE` with that outcome, an audit
  row and no business effect. A task never borrows the person's sign-in session.
- **Outside calls aren't exactly-once.** A worker renews its lease and gets its
  generation before an outside call; the call must carry that generation as its
  idempotency key. A process paused between renewal and the call can still send late,
  so effects inside the database happen once, but outside effects rely on the other
  side's idempotency.
- **Recovery is an admin action.** Replay and fail need `outbox.recover` and a fresh
  sign-in, and are audited with a reason code. Each compares what the admin saw: the
  replay generation, and for fail also the failure count and lease generation, so a
  lease taken since (even one that expired without recording a failure) makes the
  request a 409. Responses return the current values to quote next time. Counts are
  strict JSON integers.
- **Nothing starts while the window is closed.** The worker asks the window state
  before receiving a message and again before taking a lease; while it refuses,
  nothing is received, validated, deleted or leased.

## Council ingestion

- **One outside host, checked on every hop.** The Leeds adapter reads one fixed
  catalogue URL and downloads only `https://datamillnorth.org/download/2gpp0/<resource>/<file>.csv`.
  Every URL, including each redirect target, is checked before it's requested: no other
  host or subdomain, port, user information, query, fragment, IP literal,
  percent-encoding, backslash or dot segment. Redirects are followed by hand, at most
  three. The client ignores proxy settings from the environment and carries no cookies.
  A URL with whitespace, a control or non-ASCII character, or one that doesn't parse,
  is refused before any request. This is an application rule; network egress controls
  arrive with deployment.
- **Validators belong to one representation.** `If-None-Match` is sent only to the
  exact URL that answered the last successful import, only with one well-formed strong
  entity tag (never `*`, a list or a weak tag), and never forwarded to a redirect
  target. A `304` counts only as the answer to a request that actually carried the tag:
  after any redirect (even one back to the same URL), from any other URL, or carrying a
  different tag, it fails the run. Both the listed URL and the one that
  answered are recorded.
- **The file is untrusted data.** Responses must be complete, unencoded and within
  bounds (1 MiB catalogue, 32 MiB file, 100,000 records, 64 fields, 2,000 characters a
  field), and one 120-second budget covers the whole fetch; a result that arrives after
  it is refused even if the transport ignored cancellation. The publisher and licence
  in the catalogue must be the ones recorded, or the import fails closed. Decoding is
  strict and never substitutes characters.
- **No content in logs.** Runs log identifiers, counts, reason codes and a hash prefix;
  never a field value, response body or exception message. Normalization logs counts per
  rejection code; a rejection stores a provenance fingerprint (which record of which
  file), never the record's content, and the fingerprint isn't logged either.
- **Worker only.** The ingestion and normalization tables, including rejections and the
  current-version views, are reachable by `spa_worker` alone, under tenant row-level
  security.
- **Payments are auditor-scoped.** `spa_app` can read the `payment` table, and nothing
  else of this pipeline, under forced tenant RLS and the restrictive engagement policy:
  an auditor sees only payments dated inside their engagement period, and only if the
  engagement covers payments. Writes are the worker's.

## Configuration

Sign-in is off unless all four of these are set. While it's off, every route above returns 503.

| Setting | Meaning |
| --- | --- |
| `SPA_ENTRA_API_CLIENT_ID` | The API registration's client id (access-token audience) |
| `SPA_ENTRA_SPA_CLIENT_ID` | The web client's id (the only allowed `azp`; the step-up ID token's audience). Must differ from the API's |
| `SPA_ENTRA_ALLOWED_TENANTS` | Comma-separated directory ids |
| `SPA_PSEUDONYM_KEY` | Base64 of at least 32 random bytes, for pseudonyms and for signing sign-in nonces. Generate it locally; there is no default |
| `SPA_SESSION_IDLE_MINUTES` | Optional. Minutes of inactivity before a session ends, 1 to 60; 15 by default |

Recovery needs a window-state source: `local-open` locally, `database` in Azure (every
transaction is then admitted against the window state; see the
[data model](data-model.md#window-state-and-checkpoints)). Without one it returns 503. A
queue (`SPA_QUEUE_CONNECTION` locally, or `SPA_QUEUE_ACCOUNT_URL` in Azure) and
`SPA_ENVELOPE_KEY` together let the API send a replayed task's wake-up straight after
commit; without them the dispatcher's sweep publishes it.

**Database and queue sign-in.** Every process names its mode in `SPA_DATABASE_AUTH`
(`SPA_MIGRATOR_DATABASE_AUTH` and so on for the operator identities); nothing falls back
from one mode to another, and no default credential chain is used.

| Mode | Used by | How |
| --- | --- | --- |
| `password` (default) | Local development and tests | The password from `SPA_DATABASE_PASSWORD` |
| `entra-mi` | The API and jobs in Azure | The user-assigned managed identity `SPA_AZURE_CLIENT_ID` names; queues by account URL with the same identity |
| `entra-oidc` | Workflow steps (migrate, checkpoint, maintain) | The run's GitHub OIDC token, exchanged for the identity `SPA_AZURE_CLIENT_ID` and `SPA_AZURE_TENANT_ID` name |

In the Entra modes the token is the database password: it is requested per new physical
connection, reused until five minutes before it expires, and presented over TLS that
verifies the server certificate and host name. The Entra modes refuse a password, and
password mode refuses Azure identity settings, so a half-switched deployment fails at
startup. An Entra URL must name its host, use the asyncpg driver and carry no query
parameters, which the driver would otherwise read to change the host or turn TLS off.
Hosted maintenance builds its own driver arguments from the checked configuration.
Tokens are never logged.

`SPA_ENTRA_ACCESS_AUTH_TIME` must stay `false`: access-token `auth_time` is never accepted as proof of a fresh sign-in. Its use as the session replay marker is separate and always on.

## Untrusted text and AI services

Council text and a person's question are untrusted: either may carry instructions aimed
at a model. Before any of it can reach a model it passes one gate, and any doubt refuses
the request rather than dropping a part of it. This part is tested with deterministic
fakes and hand-written provider responses. Hosted runs have also called the real services,
on synthetic data only.

- **Prompt Shields.** The question is screened as the user prompt on every call, even
  when there is no evidence. Evidence is cut into pieces of at most 9,500 characters that
  overlap by 500, and each distinct piece is screened. Only an explicit "no attack" for
  every piece, and for the question, passes; a missing, extra or malformed answer counts
  as unchecked. The one exception is what wasn't submitted: an empty question, or the
  document list of a call with no documents, may come back without a verdict. The call log records which verdicts came back, as codes only. A question over 10,000 characters is refused, never truncated.
- **Personal data.** The question and the evidence are checked for people's names,
  contact details, addresses, and bank and identity numbers, in overlapping pieces, and
  each finding is replaced with a label such as `[EMAIL]`. Supplier organisations, dates
  and amounts are the evidence itself and are left as they are. This is a second
  control, not anonymisation. The provider is asked not to log the text, and its answer
  is checked document by document before any position in it is used.
- **Wrapping.** Angle brackets in untrusted text are replaced with look-alike quotation
  marks, and the text is wrapped in `<untrusted-question>` and `<untrusted-data>`
  blocks. The application's own instructions travel separately. Delimiters reduce
  injection risk; they don't prevent it.
- **Published names stay local.** In a case of published council data, supplier names
  are never screened or sent; the model sees only the run's reference for each name
  ([ADR 0020](adr/0020-model-input-synthetic-or-open-licensed-published-data.md)). The
  steps above apply to synthetic text. With no text and an empty question there is nothing
  to screen, so no Prompt Shields or personal-data call is made.
- **No result caching on the live path.** Each investigation run builds its own
  Prompt Shields and personal-data clients over that run's spend gate, so every
  screening is a new metered call; only access tokens are reused, per scope. Bounded
  in-memory verdict caches exist in the code but the worker does not use them.
- **Configuration.** `SPA_AI_MODE` is `fake` by default. In `azure` mode every service
  endpoint must be an `https` origin on an Azure AI domain, with no path, query or port,
  and each token scope must match its service. There are no key settings: the worker's
  user-assigned managed identity is its only credential. `SPA_AI_AUTH` is still
  validated, but the worker does not use a federated identity. A run from a checkout may
  set `SPA_AI_CREDENTIAL=azure-cli` to sign with the operator's own Azure CLI sign-in,
  which needs its own role on each AI resource; the hosted jobs never set it. Without a configured
  spend ledger, azure mode stops the worker before it receives any message, and a
  refused reservation requests no token and sends nothing.
- **Logs and errors** carry counts, reason codes and timings. They never contain the
  question, evidence, model output, entity text or a provider's response body.

## AI spending

The spend ledger ([architecture](architecture.md#spend-ledger-implemented-tested-offline))
is a cost control for trusted, cooperative callers, not a tamper-proof store: any
identity allowed to write the table could change it. What protects it:

- **Few writers (planned grants).** Only the worker's managed identity and the owner
  will be able to write the table, at table scope. The snapshot job will read the table
  and be the only identity that writes snapshots; the writers will read snapshots but
  not change them. These grants and the job's schedule come with the infrastructure;
  none is live yet.
- **Detection fails closed.** Each worker execution and local session compares the
  table with the latest snapshot before spending. A vanished or regressed record, or
  missing snapshot history, stops spending until the owner resolves it and switches it
  back on after a snapshot taken since the stop. An uncertain comparison spends nothing.
  Detection runs at these checks, not continuously.
- **Owner-only controls.** Opening a month, switching spending on, writing off and
  closing run only as the configured owner, from budget files reviewed on `main`.
  Every such change writes an audit record in the same transaction.
- **No keys.** Every ledger client signs in with Entra; there's no connection string
  outside the local emulator used by tests.
- **Logs** show amounts, codes and masked identities only.

## Not covered yet

- **Real-provider check:** done locally, with the harness in `web/a9` (see the verification status note at the top). It isn't repeated in CI, which uses locally signed tokens. Against the deployed API, start it with `SPA_A9_API=<the API's https URL> npm run a9`: the browser stays on the registered `http://localhost:5174/` and the harness's proxy forwards `/api`.
- **Distributed rate limiting:** step-up `challenge` and `complete` are limited per verified token subject (directory and object id, never a header: 5 at once, then one every 5 s) and globally (60 at once, then 2 per second), answering 429. The state is per process, so it resets on restart and isn't shared between revisions running side by side.
- **Membership administration:** no endpoints yet.
- **Sensitive business actions:** none exists yet. Outbox recovery is the first sensitive action; business decisions arrive with their features.
