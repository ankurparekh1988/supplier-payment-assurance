# Deployment

How the platform is set up, deployed and torn down on Azure: Terraform creates the
infrastructure, and the app runs as a container image on Azure Container Apps.

One workflow deploys a tested commit of `main` (`deploy`), and one destroys everything at the
end of the project (`teardown`). Disaster recovery is out of scope for this portfolio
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
- **Where changes run.** The platform changes only in the pipeline, signed in with GitHub's OIDC token. The bootstrap changes only from the owner's workstation, while the platform's group is empty and both workflows are disabled with no run active or waiting (`scripts/lib/deploy-guard.sh`).
- **One approval per run.** Each run waits for one approval, in `dev-approve`, then runs unattended. Each plan is made by the read-only plan identity and shown in full in the run's summary (Terraform redacts sensitive values), encrypted, kept for a day and applied unchanged (its hash is checked).
- **A deploy deletes nothing.** Any deploy plan that would delete, replace or forget a resource stops before its apply (`scripts/window/plan_guard.py`). Jobs have their real triggers from creation and the API has its ingress from creation, so a deploy only creates and updates in place. A failed deploy is fixed forward by deploying again.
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

Before a bootstrap change, disable the deploy workflows (`gh workflow disable` for `deploy` and `teardown`) and let any run finish. Then run `scripts/bootstrap.sh`. Before changing anything, it checks:

- the subscription;
- that the repository issues immutable OIDC subjects;
- that the window group holds no resources;
- that `deploy` and `teardown` are disabled and no run is active or waiting.

The first run creates everything with local state, then moves that state into the new state account and records `TF_STATE_*` in `.env`. It prints the values for the GitHub configuration. Re-enable the workflows afterwards.

**What the bootstrap creates:**

- **State account:** `tfstate`, `tfstate-operator` and `release-manifests`. Versioned, with 30-day soft delete and previous versions kept 90 days. LRS, Entra only, with a delete lock.
- **Data account:**
  - `window-checkpoints`: archives and manifests, deleted 35 days after creation, with 1-day soft delete;
  - `checkpoint-status`: deletion proofs;
  - `reference-data`.
- **Ledger account:** the spend ledger's `spendledger` table and its `ledger-snapshots` container. Entra only, versioned, with 7-day soft delete and a delete lock. The owner may write the table and read the snapshots; `gh-cost` reads the table and writes the snapshots. The worker's identity is rebuilt every window, so the platform grants it its two ledger roles (see the role-assignment rights below).
- **The worker's queue role:** a custom role that reads a queue's properties and reads, publishes, renews, processes and deletes its messages, never deletes the queue or writes its metadata. It replaces Message Processor and the two roles granted by hand.
- **The empty window group** and the rights scoped to it.
- **A monthly budget for SPA's two resource groups only** (other projects in the subscription keep their own), alerting at 60, 90 and 100% of actual cost and 120% of forecast cost: US$15, 22.50, 25 and 30. Rounding the amount down makes every alert fire no later. **And a cost anomaly alert** on the whole subscription.
- **Six workflow identities**, each trusting only its own GitHub environment:

| Identity | Environment | Rights |
| --- | --- | --- |
| `gh-plan` | `dev-plan` | Reader on both groups, plus listing container app and job secrets (Key Vault references) to refresh them; Blob Data Contributor on `tfstate` only (the lease); reads release manifests (a resumed open's records) |
| `gh-deploy` | `dev-infra` | A custom Contributor without deleting the group, and constrained role-assignment rights on the window group and the ledger's table and snapshot container; state and release manifests; reads checkpoints and proofs (it restores); the database's Entra administrator |
| `gh-migrate` | `dev-migrate` | None in Azure; signs in to the database as `spa_migrator` |
| `gh-checkpoint` | `dev-checkpoint` | Writes checkpoints and proofs; signs in as `spa_checkpoint` |
| `gh-reaper` | `dev-reaper` | A custom role that only reads and deletes in the window group (never the group), and removes, never grants, the platform's role assignments, the worker's ledger roles included; state, release manifests; reads checkpoints and proofs |
| `gh-cost` | `dev-cost` | Reader and Cost Management Reader on the subscription; reads proofs and release manifests; reads the ledger table and writes its snapshots (never the table) |

The role-assignment rights are limited to the platform's own roles and to service principals: AcrPull, Key Vault Secrets Officer and Secrets User, Monitoring Metrics Publisher, the queue sender, and the queue worker role (Message Processor stays listed only so a deploy can remove an earlier window's assignment). At the ledger they are narrower still: Storage Table Data Contributor at the table and Storage Blob Data Reader at the snapshot container, one role at each scope. They can't name the platform's principals in advance (those are created with each window), so which principal receives a delegable role remains a matter of the reviewed workflows; Azure enforces the role and principal type.

### Before anything is billed

In order, each with the owner's explicit authorization:

1. **A read-only preflight:** region, quotas, providers, existing resources, and the month's cost so far. No spend.
2. **The bootstrap, priced, in one apply.** The stack creates the controls (identities, the budget and anomaly alert, the empty window group and its rights) and the persistent storage (state and data, cents a month) together, so they are authorized together. The authorization states the storage price, the budget amount in the billing currency with the conversion rate, the alert address, that the subscription can take the anomaly alert, and the exact reviewed plan. The budget counts only SPA's resource groups, so other projects sharing the subscription don't use SPA's headroom; the anomaly alert and the cost report still see the whole subscription, with other projects' spend shown as unattributed.
3. **Verify the controls before the first deploy,** with nothing billed: the GitHub environments and variables, and the state account's protection and the identities' scopes as created.
4. **Deploy** (section 4).

### Spend ledger (SPA-39)

The ledger is a later bootstrap change, applied only with its own authorization: about US$0.01–0.02 a month, the removal of the two hand-granted queue roles, and the hosted checks below. Nothing here runs before that. Then, in order:

1. **Apply the bootstrap** (as above). Remove the hand-granted Storage Queue Data Reader and Storage Queue Data Contributor on `spa-work`; the next deploy gives the worker the queue worker role in their place.
2. **Wire the platform:** add `TF_VAR_ledger` to `TERRAFORM_SETTINGS`, set to the bootstrap's `ledger` output (resource IDs, endpoints and the owner's object ID; nothing secret). The next deploy grants the worker its two ledger roles and gives the worker's jobs the ledger settings. Without it the worker has no ledger, and every investigation ends `FAILED(ledger_unavailable)`.
3. **Snapshots:** set the repository variables `SPA_LEDGER_TABLE_ENDPOINT` and `SPA_LEDGER_SNAPSHOT_CONTAINER_URL` from the same output, then `LEDGER_SNAPSHOTS=enabled`. The `ledger-snapshot` workflow then runs daily as `gh-cost` from `main` (its environment has no reviewer), and a failed or mismatched check fails the run.
4. **Hosted checks (AC8),** before any month is opened:
   - positive: the worker's trigger, message visibility updates and publication to `spa-work`; the worker reads and writes the table and reads the snapshots; `gh-cost` writes a snapshot;
   - denials: the worker can't delete `spa-work`, write its metadata or touch another queue; `gh-cost` can't write the table; the worker and the owner can't write snapshots; the maintenance identity has no table access.
5. **Separately authorized afterwards:** budget files and top-ups, the recorded `spa-ledger selftest`, SPA-39-CP, and the first provider call.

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
  - `SPA_WINDOW_RESOURCE_GROUP`.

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

The worker starts on its queue trigger, which counts visible messages by peeking, and each execution drains the queue (for up to 240 s) rather than taking one message. The trigger reads the queue's properties once 32 or more messages wait (a peek sees at most 32), and the worker updates a message's visibility to apply a failure's back-off and to renew it while a task runs (`messages/write`). Until the ledger's bootstrap change is applied, both come from roles granted by hand on `spa-work` (Storage Queue Data Reader and Storage Queue Data Contributor). That change gives the worker the queue worker role in Terraform instead, and the hand grants are removed.

A sweep scheduled before the first start fails and runs again at its next schedule.

## 5. Hosted runs (`hosted-run`, owner-dispatched)

Work against the deployed app, after one approval, in the same queue:

- **`seed`:** the sign-in check's test tenant and its one member, written as the migrator (`scripts/hosted/seed_member.py`). The member is the tenant's admin and its assurance analyst, so one test person can read the audit log and decide cases. The member's Entra object and directory IDs come only from the `dev-migrate` secrets `SPA_SEED_OID` and `SPA_SEED_TID`, and are never printed. Then sign in with the harness: `SPA_A9_API=<api_url> npm run a9` (see the [security model](security-model.md)). After the sign-in steps it reads the test tenant's cases, records one budget-holder query (non-final; the case stays open), and checks the replay, the conflicts, another tenant's 404 and the audit event.
  - **Queue smoke:** each seed also writes one `queue_smoke` outbox event, which has no handler. The first sweep at least 11 minutes after the seed publishes it (the sweep only republishes rows the API's own publication missed), the queue trigger starts the worker, and the worker fails it until it is dead and sent to the poison queue (about five failures, 30 s apart and growing).
- **`campaign`:** the seed (which also creates a second, member-less test tenant), then the manual `campaign` job, once: `python -m spa.jobs campaign` as the worker, with a fixed command and a one-hour bound. It refuses to start while an earlier execution hasn't ended.
  - **Per tenant:** February; March and April, normalized and resolved, then both detected at once (M2: their publications contend for the same period locks); May to August; re-detection from February; the case build. The first tenant's March and April are Leeds-size (19,043 records).
  - **M2:** each overlapping publication's outcome, read scope, unrounded lock hold and the UTC interval the publication ran (`campaign.m2`), then whether both published, with shared periods and intervals that actually overlapped, and the longest hold (`campaign.m2.result`). A hold of 2 s or more fails the run; a repeat publishes nothing new, so it doesn't re-establish M2.
  - **Proof:** a readback of the current state (`month_current_version`, `duplicate_current_run`, `duplicate_current_flag`) must find every month's current version synthetic, normalized with no rejections, resolved and detected; the exact payments (first tenant 39,086; second 1,400); exactly the planted pairs by supplier, each once with matching amounts (160 and 53); no flag outside the tenant; the latest case build sealed; and at least one case ready for review. Anything else fails the run.
  - **Recovery:** a month an interrupted run left staged is normalized once, then resumed; a rerun reuses everything stored. A step needing maintenance stops everything with exit 3. The seed clears the test tenant's sessions, so sign in again after a campaign.
- **`denials`:** read-only checks, with no seed:
  - **Sign-in refusals:** each of the six GitHub identities exchanges the job's GitHub token at Entra, as Azure login does (`scripts/hosted/oidc-denials.sh`). This runs twice: from a job with no environment, whose subject is the branch and is trusted by no identity, so all six must be refused; and from `dev-plan`, where only the plan identity signs in, which shows the request itself is sound. Every refusal must be `AADSTS700213` (no federated credential for the subject). Only the subject and each outcome are printed.
  - **Another tenant's case:** one case ID of the second tenant, read as the migrator (`scripts/hosted/foreign_case.py`). Enter it in the harness's optional field: it asks for that case with the test tenant selected and expects 404.
  - **The log:** the execution's console log, from Log Analytics, with every identifier but the two campaign tenants masked, is kept as a run artifact (`campaign-log-<execution>`, 30 days).
  - **Synthetic only:** ingest refuses synthetic data outside the campaign tenants, council data inside them, and a synthetic month where another adapter's version exists. The campaign checks each tenant's whole history before any write, and each month again before resuming it, and refuses any that isn't all synthetic.

## 6. Teardown (`teardown`, owner-dispatched)

At the end of the project, after one approval: the state must name the platform's group (`SPA_WINDOW_RESOURCE_GROUP`), and only that group's server's Entra admin leaves state (deleting the server removes it and every role; deleting it first fails while it owns the roles it created), then a destroy plan, which may only delete inside the group and never the group itself (`plan_guard.py --destroy-within`), and its apply. The platform's data goes with it. Afterwards the group must hold no resources; anything left is listed and fails the run.

azurerm can report a Container Apps delete as failed although Azure completed it. Run `teardown` again: its refresh drops what is gone, and it destroys the rest.

## 7. Costs

The bootstrap's monthly budget and anomaly alert email the owner. Scheduled jobs run a few minutes a day, and the API scales to zero, so the platform's standing cost is mostly the database server. `teardown` ends it.

## What isn't proven until deployed

- Entra sign-in and NOLOGIN refusal for each principal; TLS to the server;
- the database's network exposure as described in section 3, with the connection and refusal tests;
- that the custom deployer role, the plan identity's secret listing and every data-plane grant cover what the workflows do, without widening;
- the failed-sweep metric's name;
- the hosted performance and concurrency gate.
