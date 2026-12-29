# Deployment

How the platform is set up, deployed and torn down on Azure: Terraform creates the
infrastructure, and the app runs as a container image on Azure Container Apps.

One workflow deploys a tested commit of `main` (`deploy`), and one destroys everything at the
end of the project (`teardown`). Disaster recovery is out of scope for this
deployment: the checkpoint, restore and state-recovery tooling is implemented and tested
locally, not rehearsed hosted. What outlives the platform (state and the identities) is the
bootstrap's.

| Layer | Where | Lifetime | Applied by |
| --- | --- | --- | --- |
| Bootstrap (`infra/deployments/bootstrap`) | `rg-spa-bootstrap-uks`, plus the empty `rg-spa-dev-uks` and its rights | Persistent | The owner, from a workstation |
| Platform (`infra/deployments/platform`) | `rg-spa-dev-uks` | Until teardown | `deploy` and `teardown`, after approval |

## Rules that always hold

- **The state lease.** Every plan, apply and state operation takes it. Nothing passes `-lock=false`, `force-unlock` or `state push`; CI fails the build if anything does. A stuck lease is escalated, never broken.
- **One operation at a time.** `deploy` and `teardown` share the `spa-dev-operations` concurrency group with `queue: max`: queued runs wait in order and are never replaced.
- **Where changes run.** The platform changes only in the pipeline, signed in with GitHub's OIDC token. The bootstrap changes only from the owner's workstation, while the platform's group is empty and every operation workflow is disabled with no run active or waiting (`scripts/lib/deploy-guard.sh`). While the platform is retained, the owner's reviewed changes (`bootstrap.sh --retained`, `retire-queue-grants.sh`) take the same pause, at the reviewed commit, and make only the exact changes they check for.
- **One approval per run.** Each run waits for one approval, in `dev-approve`, then runs unattended. Each plan is made by the read-only plan identity and shown in full in the run's summary (Terraform redacts sensitive values), encrypted, kept for a day and applied unchanged (its hash is checked).
- **A deploy deletes nothing.** Any deploy plan that would delete, replace or forget a resource stops before its apply (`scripts/window/plan_guard.py`). Jobs have their real triggers from creation and the API has its ingress from creation, so a deploy only creates and updates in place. A failed deploy is fixed forward by deploying again.
- **A closed window admits nothing.** Every runtime transaction asks the window state
  first, under a lock that a transition to closing waits on, so no write lands after the
  window starts closing. The full backup is taken by the one role allowed to read every
  tenant, which logs in only for that step; the restore is verified against the backup's
  row counts and a fingerprint of every owner, grant and policy before anything is
  deleted.
- **Every workflow step runs with `pipefail`** (`defaults: run: shell: bash`).

## 1. Bootstrap (the owner, once, and for any later change)

Prerequisites: Azure CLI signed in to the subscription as an Owner, GitHub CLI signed in, Terraform 1.16.4. In `.env`:

```bash
ARM_SUBSCRIPTION_ID=<subscription>
ARM_TENANT_ID=<tenant>
TF_VAR_github_repository=<owner>/supplier-payment-assurance
TF_VAR_github_owner_id=<numeric owner id>
TF_VAR_github_repository_id=<numeric repository id>
TF_VAR_alert_email=<owner's address>
TF_VAR_monthly_budget=<the billing-currency equivalent of US$25, rounded down to the cent>
SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks
```

Before a bootstrap change, disable every operation workflow (`gh workflow disable` for `deploy`, `teardown`, `hosted-run` and `ledger-snapshot`) and let any run finish. Then run `scripts/bootstrap.sh`. Before changing anything, it checks:

- the subscription;
- that the repository issues immutable OIDC subjects;
- that the window group holds no resources;
- that those four workflows are disabled and no run is active or waiting.

The first run creates everything with local state, then moves that state into the new state account and records `TF_STATE_*` in `.env`. It prints the values for the GitHub configuration. Re-enable the workflows afterwards.

**What the bootstrap creates:**

- **State account:** `tfstate`, `tfstate-operator` and `release-manifests`. Versioned, with 30-day soft delete and previous versions kept 90 days. LRS, Entra only, with a delete lock.
- **Data account:**
  - `window-checkpoints`: archives and manifests, deleted 35 days after creation, with 1-day soft delete;
  - `checkpoint-status`: deletion proofs;
  - `reference-data`.
- **Ledger account:** the spend ledger's `spendledger` table and its `ledger-snapshots` container. Entra only, versioned, with 7-day soft delete and a delete lock. The owner may write the table and read the snapshots; `gh-cost` reads the table and writes the snapshots. The retained platform's worker gets the table and reads the snapshots, granted here to the object ID the owner verified (`TF_VAR_ledger_worker_principal_id`). No workflow identity can grant or remove anything at the ledger, and the grants never enter the platform's state, so a platform teardown never meets the account's lock.
- **The worker's queue role:** a custom role that reads a queue's properties and peeks, sends, updates (visibility), receives and deletes single messages by their receipt. It can't clear the queue (`messages/delete` is left out), delete it or write its metadata. It replaces Message Processor and the two roles granted by hand.
- **The empty window group** and the rights scoped to it.
- **A monthly budget for SPA's two resource groups only** (other projects in the subscription keep their own), alerting at 60, 90 and 100% of actual cost and 120% of forecast cost: US$15, 22.50, 25 and 30. Rounding the amount down makes every alert fire no later. **And a cost anomaly alert** on the whole subscription.
- **Six workflow identities**, each trusting only its own GitHub environment:

| Identity | Environment | Rights |
| --- | --- | --- |
| `gh-plan` | `dev-plan` | Reader on both groups, plus listing container app and job secrets (Key Vault references) to refresh them; Blob Data Contributor on `tfstate` only (the lease); reads release manifests (a resumed open's records) |
| `gh-deploy` | `dev-infra` | A custom Contributor without deleting the group, and constrained role-assignment rights on the window group; state and release manifests; reads checkpoints and proofs (it restores); the database's Entra administrator |
| `gh-migrate` | `dev-migrate` | None in Azure; signs in to the database as `spa_migrator` |
| `gh-checkpoint` | `dev-checkpoint` | Writes checkpoints and proofs; signs in as `spa_checkpoint` |
| `gh-reaper` | `dev-reaper` | A custom role that only reads and deletes in the window group (never the group), and removes, never grants, the platform's role assignments; state, release manifests; reads checkpoints and proofs |
| `gh-cost` | `dev-cost` | Reader and Cost Management Reader on the subscription; reads proofs and release manifests; reads the ledger table and writes its snapshots (never the table) |

The role-assignment rights are limited to the platform's own roles and to service principals. The deployer may grant AcrPull, Key Vault Secrets Officer and Secrets User, Monitoring Metrics Publisher, the queue sender and the queue worker role. Removal also covers Message Processor, so a teardown can still remove the assignment made before the change, but nothing may grant it again. They can't name the platform's principals in advance (those are created with each window), so which principal receives a delegable role remains a matter of the reviewed workflows; Azure enforces the role and principal type. With `TF_VAR_ai_control_plane=true` in the bootstrap's `.env` (see [AI control plane](#ai-control-plane-spa-39-cp)), the deployer may also grant, and both may remove, Cognitive Services User and Cognitive Services OpenAI User; without it, neither role is delegable.

### Before anything is billed

In order, each with the owner's explicit authorization:

1. **A read-only preflight:** region, quotas, providers, existing resources, and the month's cost so far. No spend.
2. **The bootstrap, priced, in one apply.** The stack creates the controls (identities, the budget and anomaly alert, the empty window group and its rights) and the persistent storage (state and data, cents a month) together, so they are authorized together. The authorization states the storage price, the budget amount in the billing currency with the conversion rate, the alert address, that the subscription can take the anomaly alert, and the exact reviewed plan. The budget counts only SPA's resource groups, so other projects sharing the subscription don't use SPA's headroom; the anomaly alert and the cost report still see the whole subscription, with other projects' spend shown as unattributed.
3. **Verify the controls before the first deploy,** with nothing billed: the GitHub environments and variables, and the state account's protection and the identities' scopes as created.
4. **Deploy** (section 4).

### Spend ledger (SPA-39)

The ledger is a bootstrap change to the retained platform, applied only with its own authorization: about US$0.01–0.02 a month, the queue transition and the hosted checks below. Nothing here runs before that, and nothing is torn down for it. Each owner step runs from a clean checkout of the reviewed `main` commit, with `deploy`, `teardown`, `hosted-run` and `ledger-snapshot` disabled and no run active or waiting; both scripts check that again before they change anything. In order:

1. **Verify the worker.** Read its object ID from the platform's state (`scripts/terraform.sh platform output -json`, `runtime_principal_ids.worker`). Check that it matches `az identity show -g rg-spa-dev-uks -n id-spa-worker`, and put it in `.env` as `TF_VAR_ledger_worker_principal_id`. Both scripts read the live identity again and refuse to change anything unless it's that ID, so a stale exported value can't pass.
2. **Apply the bootstrap change:** `bash scripts/bootstrap.sh --retained <commit>`. It plans against the existing bootstrap state, into a saved plan of its own that no other run can replace. It applies that plan only if `plan_guard.py --retained-bootstrap` holds:
   - the state is the bootstrap of this subscription's window group;
   - both worker ledger grants, new or already there, name the verified worker;
   - it creates only the ledger account and its lock, the owner's, `gh-cost`'s and the worker's ledger grants, and the queue worker role;
   - it updates in place only the deployer's and reaper's role-assignment conditions (the queue worker role becomes grantable, and Message Processor removable only);
   - nothing else changes, and nothing is deleted, replaced or forgotten.

   It asks for `apply`, then checks the pause, the commit and the worker again before applying.
3. **Stage the queue role:** add `TF_VAR_queue_worker_role_id` (the bootstrap's `queue_worker_role_id` output) and `TF_VAR_ledger` (its `ledger` output: endpoints, table name and the owner's object ID, nothing secret) to `TERRAFORM_SETTINGS`. Re-enable `deploy` and deploy. The plan only adds: the worker's queue worker role on `spa-work` beside its current grants, and the ledger settings on the worker identity's jobs. Message Processor stays at its address, and the ordinary no-delete guard applies unchanged.
4. **The queue transition** (separately authorized), at least 30 minutes after step 3's deploy so the new grant has taken effect: disable the workflows again and set `TF_VAR_message_processor_retired=true` in `TERRAFORM_SETTINGS`. Then run `bash scripts/retire-queue-grants.sh <commit>`.
   - **What it removes:** the worker's three old grants assigned directly on `spa-work`: Message Processor, and the hand-granted Storage Queue Data Reader and Contributor. Nothing else.
   - **What it reads first:**
     - the role's definition: the expected ID, with exactly its reviewed permissions;
     - every assignment Azure says reaches the queue, inherited ones included, for any principal;
     - the worker's direct assignments, management groups included;
     - the worker's transitive group memberships, from Microsoft Graph.
   - **When it refuses:**
     - the replacement isn't the worker's, directly on the queue, unconditioned and at least 30 minutes old;
     - any other assignment reaches the queue for the worker or one of its groups;
     - the worker's listing and the queue's listing disagree: each must show the same grants assigned directly to the worker on the queue, the replacement included, and every record of one assignment must match on principal, scope, role, condition and creation time;
     - any of that evidence can't be read or is incomplete, such as a group membership without a group ID.

     Where Graph can't be read, the owner may check in Entra that the worker belongs to no group and say so for this worker only (`SPA_OWNER_VERIFIED_NO_GROUPS=<its object ID>`).
   - **Confirming:** it shows the replacement it relies on and the grants to remove, and asks for `remove`. It then reads everything again: the pause, the commit, the worker, the role, the replacement and the removal set. If the replacement or the set isn't the same, it removes nothing.
   - **Removing:** it removes one grant at a time. Afterwards that same replacement, in both listings, must be the worker's only access to the queue, so no fallback can hide a missing permission.

   Re-enable `deploy`. Its next plan changes nothing: Message Processor is gone from Azure and from the configuration.
5. **Hosted checks (AC8),** before any month is opened, with no fallback grants left:
   - **positive:**
     - the worker's trigger starts on a message;
     - a failed task's back-off (a visibility update);
     - the worker's publication to `spa-work`, and its poison send to `spa-poison`, which it keeps through the queue sender role;
     - the worker reads and writes the table and reads the snapshots;
     - `gh-cost` writes a snapshot.
   - **denials:**
     - the worker can't delete `spa-work`, write its metadata, or reach any other queue (it can't read or receive from `spa-poison`, or send to any queue but these two);
     - `gh-cost` can't write the table;
     - the worker and the owner can't write snapshots;
     - the maintenance identity has no table access.
   - **Effective access, no clear against live work:**
     - the worker can't clear `spa-work`: the role has no `messages/delete`, and step 4's final check found nothing else reaching the queue, directly, inherited or through a group;
     - for the record, run `bash scripts/retire-queue-grants.sh <commit>` again: it removes nothing and repeats that check;
     - Clear Messages is never tried on the work queue.
6. **Snapshots:** set the repository variables `SPA_LEDGER_TABLE_ENDPOINT` and `SPA_LEDGER_SNAPSHOT_CONTAINER_URL` from the `ledger` output, then `LEDGER_SNAPSHOTS=enabled`, and re-enable `ledger-snapshot`. The workflow then runs daily as `gh-cost` from `main` (its environment has no reviewer), and a failed or mismatched check fails the run. It stays off until here; its first run is the positive `gh-cost` check.
7. **Separately authorized afterwards:** budget files and top-ups, the recorded `spa-ledger selftest`, and the first provider call. The [AI control plane](#ai-control-plane-spa-39-cp) follows step 6 as its own bootstrap change and deploy, unless the owner authorizes it together with steps 2 and 3 at the same reviewed commit.

**A new price version.** Price versions are append-only, and a month's version only ever moves forward. `enable` never changes it, and a refused `reprice` leaves the month as it was. To move an open month to a newly published version:
1. `spa-ledger disable`, then check that both months are off.
2. Let every run finish, with nothing left `SENT`.
3. Deploy the build that carries the version, and run the owner commands from that same commit.
4. `spa-ledger reprice YYYY-MM`, then read the month row.
5. Dispatch `ledger-snapshot`, then `enable` and `selftest`.

A write-off rebuilds a lost month at the highest version the chain, audits, snapshot and reservations prove. It refuses if any applied file's marker is missing, if any of that evidence names an unknown version, or if it contradicts the surviving row. It never restores lost audit records: their loss stays a snapshot mismatch, so the month stays off.

If a step fails partway or a check fails or can't be completed, stop. Keep every operation workflow paused, record the state the script lists, and escalate. The retirement script stops the same way after a partial removal, and a repeat removes only what is left. Restoring any queue right needs the owner's specific authorization for a verified need; there's no standing fallback.

**Final cleanup.** Teardown leaves the ledger and its grants alone: they're the bootstrap's. Afterwards, with the owner's authorization for the persistent cleanup:
- list the assignments at the two `ledger_scopes`: only the owner, `gh-cost` and the deleted worker's two grants;
- remove `TF_VAR_ledger_worker_principal_id` from `.env`;
- remove the ledger account's lock deliberately, delete exactly the worker's two grants by their IDs (`az role assignment delete --ids`), and nothing else;
- run `scripts/bootstrap.sh` (the window group is empty by then). Its refresh finds the grants gone, and its plan only recreates the lock;
- list the scopes again: only the owner's and `gh-cost`'s grants remain.

Nothing is left assigned to a principal that no longer exists.

### AI control plane (SPA-39-CP)

Off by default, and applied only with its own authorization; it is applied in the current deployment. The apps run with fake AI services by default; only the worker, during a separately authorized run, calls them ([first live investigation](#first-live-investigation-each-step-separately-authorized)). With `ai_control_plane` set, the platform adds, in UK South:

- **A Content Safety and a Language account,** both F0: the free tier's monthly quota is a hard stop with no overage.
- **An Azure OpenAI account** (S0, pay per token, no standing charge) with two deployments, each pinned with no automatic upgrade:
  - `chat`: GPT-5.4 mini `2026-03-17` on **Global Standard**, 20K tokens a minute;
  - `embeddings`: `text-embedding-3-large` version 1 on regional Standard, 10K tokens a minute.

  The model, version, SKU and rate are fixed in `infra/stacks/platform/ai.tf`, not settings; changing any of them is a reviewed change.
- **Three grants, all to the worker,** each on its own account: Cognitive Services User on the two F0 accounts, and Cognitive Services OpenAI User on the OpenAI account. The worker is the only application identity granted data access; anyone holding Owner on the subscription could still change that through the control plane.

Every account has local (key) authentication disabled and a custom subdomain for Entra tokens, so there are no usable keys and nothing reads them. The provider is set not to purge a deleted account (a purge needs subscription-wide rights the pipeline doesn't have); Azure purges it 48 hours after deletion.

**Where the chat model runs.** A Global Standard deployment may process prompts and responses in any Azure geography where the model is deployed; Microsoft keeps covered data at rest in the resource's designated geography, the UK. The design sends that deployment one case at a time, wholly synthetic or wholly published under a recorded open licence, under a fixed question ([ADR 0020](adr/0020-model-input-synthetic-or-open-licensed-published-data.md)). The check that enforces this before sending is built and tested offline. Chat requests come only from the worker, while live AI is set and the ledger month is enabled, on a synthetic test tenant; otherwise the app stays in fake AI mode or defers the request, and no published case has been sent. Global Standard is GPT-5.4 mini's only synchronous pay-per-token deployment type in UK South. Embeddings use regional Standard in UK South, processed within the UK geography (Microsoft may process across regions in that geography); both safety services are F0 resources in UK South.

**Rollout** (each step authorized separately; the guards are the ledger's):

1. **Bootstrap:** with `TF_VAR_ai_control_plane=true` in `.env`, `bash scripts/bootstrap.sh --retained <commit>`. On its own, the plan updates only the deployer's and reaper's role-assignment conditions in place: check that the saved plan adds exactly the two role IDs above (`a97b65f3-…` and `5e0bd9bd-…`) to the deployer's grant and removal rules and to the reaper's removal rule, and nothing else.
2. **Deploy:** add `TF_VAR_ai_control_plane=true` to `TERRAFORM_SETTINGS` and run `deploy`. Its plan only adds the three accounts, two deployments and three grants. Like every deploy, it also moves the apps to the current image, migrates the database to head if a migration is pending, and runs the smoke test. Run the bootstrap first, or Azure refuses the grants and the run stops partway.
3. **Evidence,** read only: each account's kind, SKU, region, `disableLocalAuth`, identity and subdomain; both deployments' model, version, SKU, capacity and upgrade option; each F0 service's actual monthly limit and unit; every assignment reaching each account, inherited and through groups, showing the worker's three grants and no other data access; and the cost on the deploy day and 24 to 72 hours later. No keys are listed and no endpoint is called.

Steps 1 and 2 may share the ledger's steps 2 and 3 only when both are authorized at the same reviewed commit.

Once applied, keep `TF_VAR_ai_control_plane=true` in both places until teardown. Unsetting it in the platform plans deletes, which a deploy refuses; unsetting it in the bootstrap would leave the platform unable to remove the AI grants at teardown.

If an F0 account can't be created (slot taken, region or SKU unavailable), or anything fails partway, stop: keep the workflows paused, record what exists and escalate. There is no automatic retry, no rollback that deletes, and no S0 fallback for the safety services.

## 2. GitHub configuration

**Environments:**

- `dev-approve` has the owner as required reviewer and holds no credentials.
- `dev-infra` deploys from `main` only.
- `dev-plan`, `dev-migrate`, `dev-checkpoint`, `dev-reaper` and `dev-cost` deploy from `main` only.

**Repository variables:**

- `AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID`.
- `AZURE_CLIENT_ID_{PLAN,DEPLOY,MIGRATE,CHECKPOINT,REAPER,COST}`, from the bootstrap output.
- `SPA_WINDOW_RESOURCE_GROUP`, `SPA_BOOTSTRAP_RESOURCE_GROUP` and `SPA_DATA_ACCOUNT`.
- `SPA_ADMIN_NAME`: `gh-deploy`'s Entra display name.
- `SPA_MIGRATOR_PRINCIPAL_ID` and `SPA_CHECKPOINT_PRINCIPAL_ID`: the identities' object IDs, from the bootstrap output.
- `TERRAFORM_SETTINGS`: a JSON object (non-secret; each release manifest records it) with:
  - `ARM_SUBSCRIPTION_ID`, `ARM_TENANT_ID` and the three `TF_STATE_*` values;
  - `TF_VAR_environment`, `TF_VAR_resource_group_name`, `TF_VAR_deploy_principal_id` and `TF_VAR_deploy_principal_name`;
  - the sign-in settings `TF_VAR_entra_api_client_id`, `TF_VAR_entra_spa_client_id` and `TF_VAR_entra_allowed_tenants`;
  - `SPA_WINDOW_RESOURCE_GROUP`;
  - after their own authorizations, the ledger's `TF_VAR_queue_worker_role_id`, `TF_VAR_ledger` and `TF_VAR_message_processor_retired`, `TF_VAR_ai_control_plane`, and `TF_VAR_ai_mode` (`azure` for live AI; `fake` when absent) with `TF_VAR_agent_prompt`.

**Environment secrets:**

- `PLAN_ENCRYPTION_KEY` (a random passphrase) in `dev-plan`, `dev-infra` and `dev-reaper`.
- `ALERT_EMAIL` (where the platform's alerts go) in `dev-plan` only: the plan is the only step that needs it, since the apply uses the saved plan. The variable is sensitive, so plans show it redacted. It's never a setting or variable, because those are exported to job environments that public logs show; `terraform-setup` refuses them if they hold it.
- `SPA_PSEUDONYM_KEY` and `SPA_ENVELOPE_KEY` in `dev-infra` and `dev-checkpoint`. They are set in the platform's vault by `deploy`, granted per secret, and never reach Terraform state.

**Image:** CI on `main` publishes the scanned, smoke-tested image to `ghcr.io/<owner>/supplier-payment-assurance:<sha>` with a build-provenance attestation. `deploy` deploys only that digest, after `gh attestation verify`.

## 3. The database's network exposure

PostgreSQL has no private networking: Container Apps on the Consumption plan have no fixed outbound address. The server's firewall allows "Azure services", and, because GitHub-hosted runners don't reliably count as Azure services (two of four runner connections timed out in the first window), it also allows any address. The network is therefore not a barrier; authentication is. This is a documented, owner-accepted trade-off for this setup, which holds only synthetic data and lives a few days:

- password authentication is off: every login needs an Entra token for its own role;
- TLS is verified on every connection;
- the server is destroyed by `teardown`.

Once deployed, a connection without a valid Entra token is shown refused. What remains open is reachability itself: the endpoint is visible to scanners, and connection attempts can load the small server. No other network infrastructure is added.

## 4. Deploy (`deploy`, owner-dispatched from `main`)

After one approval, for the commit given:

1. **Verify.** The commit is on `main`, its CI passed, and its image's build-provenance attestation checks.
2. **Infrastructure.** One plan and apply of the whole platform, with the apps (if any) still on the image they run.
3. **Import.** The digest into the platform's registry, confirmed by digest; the keys into the vault once, granted per secret.
4. **Apps.** The API and the jobs move to the new image: an in-place update.
5. **Database.** A database already OPEN is migrated to head (idempotent). Anything else gets the one-time start, once:
   - provision (as the administrator): the project roles, every runtime login NOLOGIN, Entra principals mapped;
   - migrate to head, then RESTORING in a new epoch (as the migrator);
   - qualify with no runtime login; enable the worker and dispatcher logins; qualify again; run the `startup` job once (it must succeed);
   - OPEN, then the API's login.

   Provisioning refuses a runtime login that is already enabled, so a first deploy that fails after its startup is torn down and deployed again.
6. **Smoke test.** `/health` and `/ready` answer 200, and an unauthenticated `/api/v1/me` gets 401.

The worker starts on its queue trigger, which counts visible messages by peeking, and each execution drains the queue (for up to 240 s) rather than taking one message. The trigger reads the queue's properties once 32 or more messages wait (a peek sees at most 32), and the worker updates a message's visibility to apply a failure's back-off and to renew it while a task runs (`messages/write`). Until the ledger's queue transition, both come from roles granted by hand on `spa-work` (Storage Queue Data Reader and Storage Queue Data Contributor). After it, the queue worker role covers both and nothing else reaches the queue (see Spend ledger above).

A sweep scheduled before the first start fails and runs again at its next schedule.

## 5. Hosted runs (`hosted-run`, owner-dispatched)

Work against the deployed app, after one approval, in the same queue:

- **`seed`:** the sign-in check's test tenant and its member, written as the migrator (`scripts/hosted/seed_member.py`). The member is the tenant's admin and its assurance analyst, so one test person can read the audit log and decide cases. An optional second person in the same directory (`SPA_SEED_OID_2`) is seeded as an analyst only: the other reader of a live investigation. Anyone else in the tenant is revoked. The member's Entra object and directory IDs come only from the `dev-migrate` secrets `SPA_SEED_OID` and `SPA_SEED_TID`, and are never printed. Then sign in with the harness: `SPA_A9_API=<api_url> npm run a9` (see the [security model](security-model.md)). After the sign-in steps it reads the test tenant's cases, records one budget-holder query (non-final; the case stays open), and checks the replay, the conflicts, another tenant's 404 and the audit event.
  - **Queue smoke:** each seed also writes one `queue_smoke` outbox event, which has no handler. The first sweep at least 11 minutes after the seed publishes it (the sweep only republishes rows the API's own publication missed), the queue trigger starts the worker, and the worker fails it until it is dead and sent to the poison queue (about five failures, 30 s apart and growing).
- **`campaign`:** the seed (which also creates a second, member-less test tenant), then the manual `campaign` job, once: `python -m spa.jobs campaign` as the worker, with a fixed command and a one-hour bound. It refuses to start while an earlier execution hasn't ended.
  - **Per tenant:** February; March and April, normalized and resolved, then both detected at once (M2: their publications contend for the same period locks); May to August; for the first tenant only, January 2025 (200 records whose one duplicate pair has the evaluation's planted instruction as its supplier name; no other month's read scope reaches it); re-detection from February; the case build. The first tenant's March and April are Leeds-size (19,043 records). A campaign stored before January 2025 was added gains that month and its one case on a rerun, and no other case changes.
  - **M2:** each overlapping publication's outcome, read scope, unrounded lock hold and the UTC interval the publication ran (`campaign.m2`), then whether both published, with shared periods and intervals that actually overlapped, and the longest hold (`campaign.m2.result`). A hold of 2 s or more fails the run; a repeat publishes nothing new, so it doesn't re-establish M2.
  - **Proof:** a readback of the current state (`month_current_version`, `duplicate_current_run`, `duplicate_current_flag`) must find every month's current version synthetic, normalized with no rejections, resolved and detected; the exact payments (first tenant 39,286; second 1,400); exactly the planted pairs by supplier, each once with matching amounts (161 and 53); no flag outside the tenant; the latest case build sealed; and at least one case ready for review. Anything else fails the run.
  - **Recovery:** a month an interrupted run left staged is normalized once, then resumed; a rerun reuses everything stored. A step needing maintenance stops everything with exit 3. The seed clears the test tenant's sessions, so sign in again after a campaign.
- **`denials`:** read-only checks, with no seed:
  - **Sign-in refusals:** each of the six GitHub identities exchanges the job's GitHub token at Entra, as Azure login does (`scripts/hosted/oidc-denials.sh`). This runs twice: from a job with no environment, whose subject is the branch and is trusted by no identity, so all six must be refused; and from `dev-plan`, where only the plan identity signs in, which shows the request itself is sound. Every refusal must be `AADSTS700213` (no federated credential for the subject). Only the subject and each outcome are printed.
  - **Another tenant's case:** one case ID of the second tenant, read as the migrator (`scripts/hosted/foreign_case.py`). Enter it in the harness's optional field: it asks for that case with the test tenant selected and expects 404.
  - **The log:** the execution's console log, from Log Analytics, with every identifier but the two campaign tenants masked, is kept as a run artifact (`campaign-log-<execution>`, 30 days).
  - **Synthetic only:** ingest refuses synthetic data outside the campaign tenants, council data inside them, and a synthetic month where another adapter's version exists. The campaign checks each tenant's whole history before any write, and each month again before resuming it, and refuses any that isn't all synthetic.

- **`agent-check`:** the one-time qualification, with the authorized `image_digest` as input. It starts the manual `agent-check` job once, by its fixed command, as the worker. It refuses a rerun, a job template on another image and an earlier execution still running. Afterwards it requires the execution itself on that image, and it keeps only the job's `agent_check` result line (`scripts/hosted/agent-check-run.sh`). A line in any other form is refused without being shown. The job checks that it runs as `spa_worker`, admits each transaction through the window, and proves isolation on the second test tenant's own case, so that tenant needs a built case. The job is always defined. Until `TF_VAR_agent_check_subject` is set it refuses before any database access, and setting or clearing the subject only updates it in place.

### First live investigation (each step separately authorized)

The owner runs these steps in order, and every step reads back its own result. `<rg>` is the window's resource group. Nothing here changes a cap, a price or a grant.

1. **Before anything:**
   - **Image and schema:** main is deployed in **fake** mode on its attested image, with migrations 0014/0015 and the deployment tuple (gpt-5.4-mini 2026-03-17, Global Standard, the worker as the only AI caller).
   - **Ledger month:** `python -m spa.ledger status 2026-12` shows December open and **disabled**. Health and snapshot are fresh.
   - **Room:** daily capacity, the run's US$0.072 of worst-case room under the month's cap and one of the day's runs remain, and the claim cut-off is still ahead. If the day's runs or the cap are short, raise them now with `python -m spa.ledger set-limits 2026-12 --runs-per-day N` (or `--cap dev=USD --cap-total-usd USD`); it takes effect at once and needs no deploy.
   - **Seed:** run `hosted-run seed` (separately authorized), with the second analyst's object ID in the `dev-migrate` secret `SPA_SEED_OID_2`, before anyone signs in and before live AI is set. It clears the test tenant's sessions and queues one smoke event, which must be dead-lettered and gone before step 4. Confirm no older worker execution is running.
2. **Qualify the AC8 case:**
   - **Set the subject:** compute it privately with `python -m scripts.hosted.digests subject < subject.json`, from the five AC8 fields. Add it to `TERRAFORM_SETTINGS` as `TF_VAR_agent_check_subject` and deploy.
   - **Run:** run `hosted-run agent-check` with the image digest. A failure stops here.
   - **Clear the subject:** remove the key, even after a failure, and deploy again. Then verify the setting is absent from the job (`az containerapp job show -g <rg> -n <agent-check job> --query "properties.template.containers[0].env[].name"`).
3. **Choose and size the case.** It must be that same qualified case, at the revision the line reports. Check the line's `members=2 flags=1 distinct_names=1 plain_names=1`, then run `python -m scripts.hosted.size_check --case-ref … --revision … --members … --flags … --distinct-names … --plain-names … --longest-bytes …` with the line's values. Anything but `fits=true` stops here. The evaluation's planted-instruction case has a longer name: size it with `--prompt direct`, which bounds a name of up to 128 bytes for the direct prompt alone. Before enabling, write down privately what the draft should hold: the pair, both amounts, the flag, its evidence and the later member the lookup must return.
4. **Turn live AI on once, with the month still disabled:**
   - **Set it:** add `TF_VAR_ai_mode=azure` to `TERRAFORM_SETTINGS`, with `TF_VAR_agent_prompt` for the A5 route (`dup-investigate-a5/6`) or without it for the direct route, and deploy. It stays set between runs.
   - **Read back:** `az containerapp job show -g <rg> -n <worker job> --query "{image:properties.template.containers[0].image,env:properties.template.containers[0].env[?starts_with(name,'SPA_AI_')||starts_with(name,'SPA_AGENT_')]}"` must show the attested image digest, the prompt and the eight settings.
   - **What a request does now:** the worker checks the month when it claims a request, not when the request is made. `QUEUED` is still pending, and runs if the month is enabled first. Only a confirmed `DEFERRED_DISABLED` has ended without a run; ask again after enabling.
5. **Enable once:**
   - **Account for pending requests first:** every case requested so far must show an ended state in its investigation tab (not queued or running), and no worker execution may be running. If one can't be accounted for, leave the month disabled.
   - **Enable:** `python -m spa.ledger enable 2026-12`, keeping its output. This is the switch, and it covers every eligible request, from any analyst and including any already queued, within the caps.
   - The month stays enabled only while every run so far has reconciled `complete`.
6. **Run one request at a time.** For each run:
   1. **Request:** the requester signs in through the local review screen against the hosted API (`SPA_DEV_API`, see [operations](operations.md#signing-in-locally)) and makes one deliberate request for that run's case. If anything is unclear, or after signing in again, recover by reading only: never a second request.
   2. **Check the draft:** the tab follows the run and shows the draft, labelled "AI-generated draft. Not a decision.". Follow a member and a flag citation, and compare the claims and the looked-up member with the record from step 3. The second analyst opens the same case and sees the same draft, marked as requested by a colleague. The analyst's decision is theirs, apart from these platform controls and from any audit.
   3. **Reconcile it before the next request:**
      - **Snapshot:** run `ledger-snapshot` and download the snapshot.
      - **Evidence line:** from Log Analytics, save exactly one line to the summary file: the run's `agent.run_summary` line, or its `agent.run_trail` line if it ended early. A second line is refused. A draft the validator refused on synthetic data also logs an `agent.refused_draft` line with the draft, its failing rule, the claim or item it failed at and every other failing check; keep it beside the evidence, not in the summary file.
      - **Reconcile:** compute the masked run reference (`python -m scripts.hosted.digests run-ref`, with the run's `run_no` and `attempt` 0; if no run matches, the claim was retried, so try 1 and then 2), then run `python -m scripts.hosted.reconcile_calls --snapshot … --summary … --run-ref … --prompt …`.
      - **Read the status:** only `status=complete` is a clean run. It needs every field once and well formed, `failures=none`, every reservation settled, Shield and PII before the first chat, the prompt's chat calls (A5 two, direct one), no other operation and committed registration. For A5 it also needs a released lookup of the flag's later member, bound into request two; direct has no lookup. Whether the draft cites correctly is the validator's check, recorded in `failures`. `diagnostic` explains a run that made no calls or ended early with nothing held against it, and is never a clean run. `stop` and `fail` end the session.
      - **Also check:** quotas, holds and actual cost against the estimate.
   4. **Wait at least 60 seconds** after this run's close before the next request, so two runs never share a minute's token limit.

   **Stop at once:** anything but `status=complete`, any UNKNOWN, an outstanding SENT, a mismatch, a truncation, an unexpected outcome or unexpected evidence, or any doubt, goes straight to step 7. A clean run grants no further run.
7. **On every exit after enable, at the end or at a stop:** `python -m spa.ledger disable`, keeping its output, then check the month with `python -m spa.ledger status 2026-12`. No deploy is needed.
   - If the disable can't be confirmed, remove `TF_VAR_ai_mode` and deploy: the worker then has no AI settings at all.
   - A run that ended in the stop is still reconciled as in step 6.3.

**Changing the prompt**, from the A5 route to the direct one:
   1. Disable the month and check it, as in step 7.
   2. Account for pending requests, as in step 5: a queued one would run under the new prompt.
   3. Set `TF_VAR_agent_prompt` and apply it: deploy, or, where the owner allows it, update that one setting on the worker job directly. `TERRAFORM_SETTINGS` holds the same value either way, so the next deploy keeps it.
   4. Read the worker's settings back as in step 4: the new prompt, and nothing else changed. Then enable again.

A clean A5 run comes first, then direct runs. Planted attacks, embeddings and the evaluation are separate.

**Before the first live run, and after any prompt or draft change: the local draft loop.** `python -m scripts.hosted.draft_loop --endpoint https://<openai account>.openai.azure.com --deployment <chat deployment> [--cases all] [--prompt both] [--runs 3] [--out attempts.jsonl]` runs the worker's own runner on made-up cases (the same supplier and amount in one month or across two, a matched credit, a missing date, a different supplier, a pair six days apart across a month end, and both reversals incomplete), never the hosted A5 or evaluation cases, with the ledger in memory: no hosted run, request or deploy. Only the chat calls leave the machine, as the signed-in Azure CLI identity, which needs the Cognitive Services OpenAI User role on the account. Shield and PII answer clean locally, so the hosted run still screens for real. Each attempt prints its outcome, every failing check (not only the first), tokens, cost and draft; the end shows the passes per case and prompt, the judged count and the known cost, with any calls not yet settled and their upper bound. The defaults (seven cases, both prompts, three runs: 42 attempts) fit the default `--max 42`. It exits 0 only if every attempt drafted. Change the prompt or the offer locally and run it again; open the PR only once it passes. Its calls are outside the app's ledger; Azure's budget and anomaly alerts cover them.

## 6. Teardown (`teardown`, owner-dispatched)

At the end of the project, after one approval: the state must name the platform's group (`SPA_WINDOW_RESOURCE_GROUP`), and only that group's server's Entra admin leaves state (deleting the server removes it and every role; deleting it first fails while it owns the roles it created), then a destroy plan, which may only delete inside the group and never the group itself (`plan_guard.py --destroy-within`), and its apply. The platform's data goes with it. Afterwards the group must hold no resources; anything left is listed and fails the run.

azurerm can report a Container Apps delete as failed although Azure completed it. Run `teardown` again: its refresh drops what is gone, and it destroys the rest.

Deleted AI accounts stay soft-deleted for 48 hours before Azure purges them; until then their F0 slots stay taken.

## 7. Costs

The bootstrap's monthly budget and anomaly alert email the owner. Scheduled jobs run a few minutes a day, and the API scales to zero, so the platform's standing cost is mostly the database server. `teardown` ends it.

## What isn't proven until deployed

- Entra sign-in and NOLOGIN refusal for each principal; TLS to the server;
- the database's network exposure as described in section 3, with the connection and refusal tests;
- that the custom deployer role, the plan identity's secret listing and every data-plane grant cover what the workflows do, without widening;
- the failed-sweep metric's name;
- the AI accounts and deployments as pinned, F0 entitlements, and the worker as the only principal with data access to them;
- the hosted performance and concurrency gate.
