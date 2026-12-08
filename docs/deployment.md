# Deployment

How the hosted window is set up, opened, closed and torn down on Azure. Nothing here has been
applied yet; the infrastructure and workflows are validated offline (format, validate,
mock-provider tests, the deploy guard and the lock-bypass lint) in CI.

The window is temporary: a few authorized days, then the platform is destroyed and the data
lives on as a verified checkpoint. What outlives every window (state, checkpoints, the ledger
and the identities) is the bootstrap's.

| Layer | Where | Lifetime | Applied by |
| --- | --- | --- | --- |
| Bootstrap (`infra/deployments/bootstrap`) | `rg-spa-bootstrap-uks`, plus the empty `rg-spa-dev-uks` and its rights | Persistent | The owner, from a workstation, between windows only |
| Platform (`infra/deployments/platform`) | `rg-spa-dev-uks` | One window | The workflows, after approval |

## Rules that always hold

- **The state lease.** Every plan of record, apply, destroy and state operation takes it.
  - Nothing passes `-lock=false`, `force-unlock` or `state push`; CI fails the build if anything does.
  - A stuck lease stops the operation and is escalated, never broken.
- **One operation at a time.** Every workflow that touches Azure or state is in the `spa-dev-operations` concurrency group, and none is cancelled.
  - GitHub keeps only one waiting run per group: dispatching another operation while one waits replaces the waiting one. The owner dispatches one operation at a time.
  - The scheduled reaper stands back whenever another operation is running or waiting, and only its destroy joins the group.
- **Where changes run.**
  - The platform changes only in the pipeline, signed in with GitHub's OIDC token.
  - The bootstrap changes only from the owner's workstation, and only while the window group is empty (`scripts/lib/deploy-guard.sh`).
- **Approvals.** Every create, destroy and rollback is applied in `dev-infra`, after its required reviewer approves. A close and a hosted maintenance run start with a `dev-infra` approval before anything changes.
  - The plan is made first, by the read-only plan identity.
  - It is encrypted and kept for one day, and applied unchanged.
- **Release manifests.** Each apply writes `release-manifests/<epoch>/<deployment>-<serial>.json`. It records:
  - the configuration commit and the Terraform variables' names and hash (never their values);
  - the backend key, the provider lock hash and the Terraform version;
  - the image digest, the plan hash and the approving run.
- **Destroys.**
  - Only on a recorded, verified checkpoint proof for the window's epoch, checked again immediately before the apply.
  - Only if the plan deletes exactly the proved inventory (`scripts/window/destroy_scope.py`).
  - The window's resource group itself is never deleted.

## 1. Bootstrap (the owner, once, and for any later change)

Prerequisites: Azure CLI signed in to the subscription as an Owner, GitHub CLI signed in, Terraform 1.16.4. In `.env`:

```bash
ARM_SUBSCRIPTION_ID=<subscription>
ARM_TENANT_ID=<tenant>
TF_VAR_github_repository=<owner>/supplier-payment-assurance
TF_VAR_github_owner_id=<numeric owner id>
TF_VAR_github_repository_id=<numeric repository id>
TF_VAR_alert_email=<owner's address>
TF_VAR_monthly_budget=<budget in the billing currency>
SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks
```

Run `scripts/bootstrap.sh`. Before changing anything, it:

- checks the subscription;
- checks that the repository issues immutable OIDC subjects;
- checks that the window group holds no resources.

The first run creates everything with local state, then moves that state into the new state account and records `TF_STATE_*` in `.env`. It prints the values for the GitHub configuration.

**What the bootstrap creates:**

- **State account:** `tfstate`, `tfstate-operator` and `release-manifests`. Versioned, with 30-day soft delete and previous versions kept 90 days. LRS, Entra only, with a delete lock.
- **Data account:**
  - `window-checkpoints`: archives and manifests, deleted 35 days after creation, with 1-day soft delete;
  - `checkpoint-status`: deletion proofs;
  - `reference-data`.
- **Ledger account:** table `spendledger` and container `ledger-snapshots`, with owner grants only.
- **The empty window group** and the rights scoped to it.
- **The subscription budget and a cost anomaly alert.**
- **Six workflow identities**, each trusting only its own GitHub environment:

| Identity | Environment | Rights |
| --- | --- | --- |
| `gh-plan` | `dev-plan` | Reader on both groups, plus listing container app and job secrets (Key Vault references) to refresh them; Blob Data Contributor on `tfstate` only (the lease) |
| `gh-deploy` | `dev-infra` | A custom Contributor without deleting the group, and constrained role-assignment rights on the window group; state and release manifests; reads checkpoints and proofs (it restores); the database's Entra administrator |
| `gh-migrate` | `dev-migrate` | None in Azure; signs in to the database as `spa_migrator` |
| `gh-checkpoint` | `dev-checkpoint` | Writes checkpoints and proofs; signs in as `spa_checkpoint` |
| `gh-reaper` | `dev-reaper` | A custom role that only reads and deletes in the window group (never the group), and removes, never grants, the platform's role assignments; state, release manifests; reads proofs |
| `gh-cost` | `dev-cost` | Reader and Cost Management Reader on the subscription; reads proofs |

The role-assignment rights are limited to the platform's own roles and to service principals: AcrPull, Key Vault Secrets Officer and Secrets User, Monitoring Metrics Publisher, and the queue sender and processor.

## 2. GitHub configuration

**Environments:**

- `dev-infra` has the owner as required reviewer.
- `dev-plan`, `dev-migrate`, `dev-checkpoint`, `dev-reaper` and `dev-cost` deploy from `main` only.
- The reaper's and the cost report's environments have no reviewer: they run on a schedule.

**Repository variables:**

- `AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID`.
- `AZURE_CLIENT_ID_{PLAN,DEPLOY,MIGRATE,CHECKPOINT,REAPER,COST}`, from the bootstrap output.
- `SPA_WINDOW_RESOURCE_GROUP` and `SPA_DATA_ACCOUNT`.
- `SPA_ADMIN_NAME`: `gh-deploy`'s Entra display name.
- `SPA_MIGRATOR_PRINCIPAL_ID` and `SPA_CHECKPOINT_PRINCIPAL_ID`: the identities' object IDs, from the bootstrap output.
- `TERRAFORM_SETTINGS`: a JSON object with:
  - `ARM_SUBSCRIPTION_ID`, `ARM_TENANT_ID` and the three `TF_STATE_*` values;
  - `TF_VAR_environment`, `TF_VAR_resource_group_name`, `TF_VAR_deploy_principal_id`, `TF_VAR_deploy_principal_name`, `TF_VAR_alert_email`;
  - the sign-in settings `TF_VAR_entra_api_client_id`, `TF_VAR_entra_spa_client_id` and `TF_VAR_entra_allowed_tenants`;
  - `SPA_WINDOW_RESOURCE_GROUP`.

**Environment secrets:**

- `PLAN_ENCRYPTION_KEY` (a random passphrase) in `dev-plan`, `dev-infra` and `dev-reaper`.
- `SPA_PSEUDONYM_KEY` and `SPA_ENVELOPE_KEY` in `dev-infra` and `dev-checkpoint`. They are set in the window's vault by the open workflow, granted per secret, and never reach Terraform state.

**Image:** CI on `main` publishes the scanned, smoke-tested image to `ghcr.io/<owner>/supplier-payment-assurance:<sha>` with a build-provenance attestation. A window deploys only that digest, after `gh attestation verify`.

## 3. Open a window (`window-open`, owner-dispatched from `main`)

Inputs:

- the commit on `main`;
- `expires_at` in UTC (`YYYY-MM-DDTHH:MM:SSZ`), in the future and within 10 days;
- `first_window`, set only when no checkpoint has ever been proved. Without it, finding no proof stops the run instead of starting from an empty database.

The steps, in order:

1. **Verify.** The commit is on `main`, its CI passed, and its image's attestation verifies.
2. **Epoch.**
   - A new window gets a new UUID version 7.
   - A re-run reads it back from the resources' `window_epoch` tag and keeps the same image.
   - A window that is already active (ingress or job triggers) is refused: close it first.
3. **Base apply.** Everything but the apps, with `activated=false`.
4. **Import.** The digest into the window registry, confirmed by digest. The keys go into the vault, granted per secret.
5. **Apps apply.** The API and the jobs, running that digest. There is no ingress, and every job trigger is manual.
6. **Restore** (as the administrator).
   - Provisioning creates every runtime login NOLOGIN and maps the Entra principals.
   - If the database is empty, the latest proved checkpoint is restored. Its manifest is checked against the proof, and its archive against the manifest.
   - The first window has none, and migrates to head instead.
7. **Verify the restore** (as `spa_checkpoint`): counts, outbox state, forced row-level security and the catalog against the manifest.
8. **Cut the checkpoint role:** NOLOGIN, then its sessions are ended, then a reconnect is proven refused.
9. **Start state** (as the migrator).
   - `begin-restore` in this epoch; a re-run resumes, and a filled database that isn't this epoch's restore stops the run.
   - Then the restore obligations, then lease reconcile.
10. **Startup** (as the administrator).
    - Qualify with no runtime login.
    - Enable the worker and dispatcher logins, then qualify again.
    - Run the `startup` job once: the republish sweep in startup mode, a fixed command. It must succeed.
11. **OPEN:** the last state change.
12. **The API's login,** then the **activation apply**, which adds ingress and the job triggers.

A failure at any step stops the run with the window not open, and the checkpoint role is fenced again whatever its verification did.

**Re-running after a failure.**

- Up to `begin-restore`, a re-run carries on: the apps and image are kept and the restore is redone into an empty database.
- After `begin-restore`, the obligations, reconcile and startup sweep have changed the data, so the re-run's verification no longer matches the manifest and the run stops. That is deliberate: the owner drops and recreates the `spa` database and re-runs, and the restore starts again from the proved checkpoint.

## 4. Close a window (`window-close`, owner-dispatched)

1. **CLOSING.** No new runtime transaction is admitted.
2. **Deactivation apply:** no ingress, no triggers.
3. **Drain,** for at most 30 minutes: no API replica and no running job execution, both checked.
4. **Cut every runtime login:** NOLOGIN, then sessions ended. A fixed probe job per identity then proves a real reconnect is refused for `spa_app`, `spa_worker` and `spa_dispatcher`. The scanner has no principal.
5. **CLOSED:** zero live leases first, and the transition itself refuses unless the cut holds.
6. **Checkpoint** (as `spa_checkpoint`): the dump, then the archive and manifest stored create-only.
7. **Restore-verify:**
   - the same archive is restored into `spa_verify` by the administrator;
   - it is verified as `spa_checkpoint`;
   - then the proof is recorded for exactly this window's inventory.
8. **The checkpoint role is cut and `spa_verify` dropped,** whatever happened, and a reconnect as `spa_checkpoint` is proven refused.
9. **Destroy:** the proof is checked again, and the plan must delete exactly the inventory.

The close starts with a `dev-infra` approval. A re-dispatched close resumes past the fence it already holds (CLOSING or CLOSED in the same epoch).

A failure or an unknown before the proof means no destroy: the window stays up, attended.

## 5. Teardown, the reaper and the cost report

- **`teardown`** finishes a destroy that a close left undone, with the same proof check and inventory check. There is no override.
  - If a destroy stopped partway, the remaining resources no longer equal the proved inventory, so neither `teardown` nor the reaper will delete them.
  - That is an attended recovery: the owner reconciles state as for TF-03 and removes what remains with a reviewed plan.
- **`reaper`** runs hourly.
  - For a window group still holding resources past `expires_at`, it deletes only on a proof for that epoch whose inventory matches the live resources.
  - Otherwise it opens or updates an escalation issue, every run.
  - It is best effort, not a cost cap.
- **`cost-report`** runs daily, as C14, and reports:
  - month-to-date cost per project resource and meter, deleted resources included;
  - billed window days (at most 10 a month);
  - Container Apps replica-seconds against the 800,000 allowance, with a stop at 640,000;
  - data freshness;
  - resources past their expiry;
  - checkpoint notices 7 days and 1 day before expiry.

  Anything needing action fails the run and opens or updates an issue. If the schedule doesn't run, the owner checks costs manually that day and records it in the weekly entry.
- **`maintain`** runs `spa.db.maintain --hosted` for one stage, after a `dev-infra` approval. The target comes only from the deployment outputs, and it runs as the migrator.

## 6. State recovery (TF-03) and rollback (TF-04)

**Recovery takes the newest good state forward, never an older one back:**

1. Pause writers: disable the workflows, and leave the lease held.
2. Preserve the newest version.
3. Check lineage, serial and inventory against Azure.
4. Reconcile or import.
5. Run a fresh reviewed plan.

A partial apply is recovered the same way: a fresh plan must converge. Deleted or overwritten state is recoverable from blob versions and soft delete.

**Rollback** starts from the previous approved release manifest and the latest state. Its configuration commit and image digest go through a reviewed plan, and nothing is applied that the reviewer hasn't seen.

Both are rehearsed in the authorized window, in an isolated resource group under their own state key, never the window's.

## What isn't proven until the authorized window

These are proven only on the real server, in an authorized window, before anything relies on them:

- Entra sign-in and NOLOGIN refusal for each principal;
- `BYPASSRLS` for the checkpoint role on Azure;
- TLS to the server;
- the failed-sweep metric's name;
- that the custom deployer and reaper roles cover every create and delete the platform needs;
- that nothing Azure adds on its own (Application Insights' generated rules are turned off) makes the live inventory differ from the proved one;
- the temporary runner firewall rule the design asked for is not used: Container Apps on the Consumption plan need the "Azure services" rule, which already admits the runners, and every login needs its own Entra token;
- every hosted gate: TF-01 to TF-05, the hosted performance and concurrency gate, A1 billing.
