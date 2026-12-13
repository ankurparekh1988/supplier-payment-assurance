# Hosted evidence: the deployed slice (CP1)

These results were read from the deployed dev environment in Azure (UK South), from
workflow logs, Log Analytics and read-only `az` queries, between 2026-12-11 and
2026-12-12. Every tenant is synthetic and every identifier is masked. Nothing here is
estimated; timings come from log timestamps and are accurate to a few seconds.

The environment is deliberately small (Container Apps on the Consumption profile,
PostgreSQL Flexible Server Standard_B1ms, scale to zero), so these figures show that the
slice works hosted, not hosted throughput.

## The hosted campaign (M1, M2)

One `hosted-run campaign` execution
([run 48873555533](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/48873555533),
revision `e92ef3c`) took synthetic months for two tenants through ingest, normalize,
resolve, detect and the case build, as the worker.

| Check | Result |
| --- | --- |
| M1: two consecutive Leeds-size months (19,043 records each) through the whole pipeline | All 7 months of the first tenant ingested, normalized (0 rejected), resolved and detected, in about 3 min |
| Case build, first tenant | Sealed, 160 cases |
| Readback, first tenant | 39,086 payments; exactly the 160 planted pairs; 0 flags outside the tenant; 120 cases ready for review |
| M2: publication lock hold, with overlapping-period publications | Both tenants published with shared periods and overlapping intervals. Longest hold 0.132 s (holds 0.071, 0.132, 0.060 and 0.031 s), against a 2 s limit |
| Whole execution | About 4 min of its 1-hour bound |

The second tenant's case build failed in that run, deterministically: a guard checked
case lines through a join the planner chose, not by key. After the fix,
[run 48921505299](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/48921505299)
(revision `7dece41`) resumed it: sealed, 53 cases, and both readbacks passed (second
tenant: 1,400 payments, exactly the 53 planted pairs, 0 flags outside it, 13 cases ready
for review). That resumed run reused the stored months; it isn't a fresh full-size
campaign on the final revision.

The lock holds are for Leeds-size months. The 2.002 s local hold at the design cap (see
the [README](../../README.md#limitations-and-trade-offs)) hasn't been repeated hosted.

## Sign-in and the case flow through the deployed API

The sign-in harness (`web/a9`, run on the owner's machine with `SPA_A9_API` set to the
deployed API) signed in a real Entra test account in the synthetic test tenant, then ran
the case flow. Revision `0a8f318` was deployed; the harness ran from `f213695`. A second
run (revision `d6bfe09` deployed, harness from `0f4dc32`) repeated every step with the
same results and added the case-ID check below. Its output, as shown (claim presence and outcomes only, never tokens, IDs or amounts):

| Step | Result |
| --- | --- |
| `/me` before step-up (expect 401 `reauth_required`) | 401 `reauth_required` |
| Challenge, then step-up sign-in: nonce equals the challenge | yes |
| Step-up complete (expect 204), then `/me` (expect 200) | 204, 200 |
| Silent refresh: sign-in time and session unchanged; `/me` (expect 200) | yes, 200 |
| Tenant summary (expect 200): evidence state and coverage | 200: `CURRENT`, `PARTIAL` |
| Open cases, detail, members (expect 200) | 200, 200, 200 (20 cases on the first page) |
| Decision: budget-holder query (expect 200) | 200 |
| Same request, same key (expect 200, replayed) | 200, replayed |
| Same key, another decision (expect 409 `idempotency_conflict`) | 409 `idempotency_conflict` |
| The version seen before the query (expect 409 `conflict_version`) | 409 `conflict_version` |
| Another tenant's cases, and this case through another tenant (expect 404) | 404, 404 |
| A real case of the other tenant, by its ID, with the test tenant selected (expect 404) | 404 |
| Audit events (expect 200): the query recorded once; refused decisions on the case | 200: 1; 2 (the two 409s) |

The query is non-final: the case stays open and its version moves once. Coverage is
`PARTIAL` because some cases have a missing or incomplete month, so the tenant's exposure
figure is a lower bound, never shown as a zero.

## Routes and scaling

| Check | Result |
| --- | --- |
| Public routes | `/health` and `/ready` 200; without a token, or with an invalid one, `/api/v1/me` and `/api/v1/cases` 401 (`WWW-Authenticate: Bearer`, `no-store`, problem JSON); unknown path 404; plain HTTP redirects to HTTPS |
| Schema routes | `/docs` and `/openapi.json` answer without a token; they describe the schema only, with no data |
| Scale to zero | The API had 0 replicas in 9 of 12 hours and when read; it runs only when called |
| Cold start | First `/health` from 0 replicas 24.2 s; `/ready` then 1.05 s; warm `/health` 0.29 s |
| Cost, month to date | About CAD 0.33 for the resource group (container registry almost all of it); a monthly budget and two metric alerts are enabled |

## Identity and the database

| Check | Result |
| --- | --- |
| Queue roles, at queue scope only | API: send to `spa-work`. Dispatcher: send to `spa-work` and `spa-poison`. Worker: process `spa-work` and, by the manual grants below, read its properties and update its messages; send to `spa-poison` |
| Storage | Shared keys off, TLS 1.2 minimum |
| PostgreSQL 16 | Password sign-in off, Entra only; TLS required (1.2 minimum); no extensions installed |
| Key Vault and registry | Key Vault RBAC only; registry admin user and anonymous pull off |
| GitHub sign-in to Azure | Each workflow identity trusts exactly one GitHub environment; the migration identity has no Azure role, only database sign-in |
| GitHub sign-in refusals | Each of the six identities exchanged a job's GitHub token at Entra ([run 49066729326](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/49066729326)). From a job with no environment (subject: the `main` branch), all six were refused with `AADSTS700213`, no federated credential for the subject. From `dev-plan`, the plan identity signed in, which shows the request was sound, and the other five were refused the same way |
| Dispatcher sweep | Every 15 minutes (`failed=0 ok=True`). Runs took 30 to 53 s, almost all start-up; on 2026-12-12 three finished their work but overran the 60 s bound and were stopped, which fired the failed-sweep alert. The bound is now 120 s |

## The queue path: trigger, worker, poison

Each seed writes one `queue_smoke` event that no handler takes. The dispatcher's sweep
publishes it, the queue trigger starts the worker, and the worker fails it until it is
dead, then the sweep publishes it to the poison queue. Run twice on 2026-12-12 (times UTC):

| Step | First seed | Second seed |
| --- | --- | --- |
| Event written | 21:07:42 | 22:32:00 |
| Published by the sweep (the first one at least 11 minutes later) | 21:30:26 | 22:45:32 |
| Worker started by the trigger, unattended | 21:30:46 | 22:45:46 |
| Failures 1 to 5 | 21:31:12, 21:36:42, 21:42:12, 21:46:13, 21:47:49 | 22:46:08, 22:47:12, 22:48:43, 22:50:41, 22:53:10 |
| Dead after the fifth failure | 21:47:49 | 22:53:10 |
| Poison publication (`poisoned=1`, `failed=0`) | 22:00:31 | 23:00:26 |
| Worker executions, all exiting cleanly | 6 | 5 |

The first seed found two permission gaps the local emulator can't show, since it enforces
no roles:

- **The trigger's queue read.** From the first deploy until 06:14 on 2026-12-12, trigger
  polls were refused (403), so the worker could never have started. Storage Queue Data
  Reader on `spa-work` fixed it: no trigger failure since, across both seeds.
- **The worker's visibility update.** The worker couldn't apply a failure's back-off
  (`outbox.queue_unavailable: visibility update` on each failure), so a failed message
  came back after the 5-minute receive window instead, and the sweep published a second
  copy, which the worker discarded as a duplicate (`outbox.duplicate`). Nothing was
  lost or applied twice. Storage Queue Data Contributor on `spa-work` fixed it: in the
  second seed the gaps between failures were 64, 91, 118 and 149 s (the 30, 60, 90 and
  120 s back-offs plus the trigger's poll and start-up), with no warnings and no second
  copy.

Both roles were granted by hand, outside Terraform; the
[deployment notes](../deployment.md) record how they move into the bootstrap.
