# Deployment

How the hosted window is set up, opened, closed and torn down on Azure. Nothing here has been
applied yet; the infrastructure and workflows are validated offline (format, validate,
mock-provider tests, the deploy guard and the lock-bypass lint) in CI.

The window is temporary: a few authorized days, then the platform is destroyed and the data
lives on as a verified checkpoint. What outlives every window (state, checkpoints and the
identities) is the bootstrap's.

| Layer | Where | Lifetime | Applied by |
| --- | --- | --- | --- |
| Bootstrap (`infra/deployments/bootstrap`) | `rg-spa-bootstrap-uks`, plus the empty `rg-spa-dev-uks` and its rights | Persistent | The owner, from a workstation, between windows only |
| Platform (`infra/deployments/platform`) | `rg-spa-dev-uks` | One window | The workflows, after approval |

## Rules that always hold

- **The state lease.** Every plan of record, apply, destroy and state operation takes it.
  - Nothing passes `-lock=false`, `force-unlock` or `state push`; CI fails the build if anything does.
  - A stuck lease stops the operation and is escalated, never broken.
- **One operation at a time, in order.** Every workflow that touches the window (open, close, teardown, maintain, the reaper, and the cost report's stop) is in the `spa-dev-operations` concurrency group with `queue: max`.
  - Queued runs wait in order (up to 100) and are never cancelled or replaced, so a scheduled reaper can't displace the owner's waiting close.
  - Each run checks what it needs inside its own turn; nothing relies on polling for other runs.
- **Where changes run.**
  - The platform changes only in the pipeline, signed in with GitHub's OIDC token.
  - The bootstrap changes only from the owner's workstation, and only while the window group is empty and every window workflow is disabled with no run active or waiting (`scripts/lib/deploy-guard.sh`).
- **Approvals.** Every create, destroy and rollback is applied in `dev-infra`, after its required reviewer approves. A close and a hosted maintenance run start with a `dev-infra` approval before anything changes.
  - The plan is made first, by the read-only plan identity, and shown in full in the run's summary for the approver (Terraform redacts sensitive values).
  - It is encrypted, kept for one day, and applied unchanged (its hash is checked). Re-running only a failed apply uses that same reviewed plan; if state moved meanwhile, Terraform refuses the stale plan.
- **Every other apply re-reads the window** just before applying: every live resource must still carry the run's epoch, and only the base apply may find the group empty, so a run queued behind a close or another open can't touch the newer window. Except switching it off, nothing is applied once the window has expired; a billable apply (the base and an activation) also needs its cost gate's report from the last 30 minutes, so approval latency never stands in for headroom. Each apply attempt is recorded before it starts, for the window-day count; an attempt that fails and leaves the group empty records that too, which ends its interval.
- **Cancelling a run** stops everything except the cleanup steps (the checkpoint role's cut and probe, and the scratch copy's removal).
- **Ordinary plans delete nothing.** Any plan other than a proved destroy that would delete, replace or forget a resource stops before approval (`scripts/window/plan_guard.py ordinary`). An unexpected replacement is handled attended, never applied.
- **Release manifests.** Each apply writes `release-manifests/<epoch>/<deployment>-<stage>-<run>-<attempt>.json`, create-only. It records what reproduces the apply:
  - the non-secret inputs themselves: the Terraform variables, the `TERRAFORM_SETTINGS` values, and the subscription, tenant and deployer IDs the apply took from secrets;
  - once the keys exist, their immutable Key Vault version IDs (references, never values);
  - the backend account, container and key, and the state's lineage and serial;
  - the configuration commit and workflow, the lock file hash, the Terraform and provider versions;
  - the plan hash and the approving run and environment.
- **Destroys.**
  - Only on a recorded, verified checkpoint proof for the window's epoch.
  - Immediately before the apply, inside the queue: the live resources are read again; every one must carry this epoch's tag; they must equal the state's inventory and the proof's; and the plan must delete exactly them (`plan_guard.py destroy`).
  - Only known deletions pass: the inventoried resources, their children in the same group, and the state-only name suffix. Anything else (another group or subscription, the group itself, an unknown ID) stops the destroy.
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
TF_VAR_monthly_budget=<the billing-currency equivalent of US$25, rounded down to the cent>
SPA_WINDOW_RESOURCE_GROUP=rg-spa-dev-uks
```

Before a bootstrap change, disable the window workflows (`gh workflow disable` for `window-open`, `window-close`, `teardown`, `maintain`, `reaper` and `cost-report`) and let any run finish. Then run `scripts/bootstrap.sh`. Before changing anything, it checks:

- the subscription;
- that the repository issues immutable OIDC subjects;
- that the window group holds no resources;
- that every window workflow is disabled and no run is active or waiting.

The first run creates everything with local state, then moves that state into the new state account and records `TF_STATE_*` in `.env`. It prints the values for the GitHub configuration. Re-enable the workflows afterwards.

**What the bootstrap creates:**

- **State account:** `tfstate`, `tfstate-operator` and `release-manifests`. Versioned, with 30-day soft delete and previous versions kept 90 days. LRS, Entra only, with a delete lock.
- **Data account:**
  - `window-checkpoints`: archives and manifests, deleted 35 days after creation, with 1-day soft delete;
  - `checkpoint-status`: deletion proofs;
  - `reference-data`.
- **No ledger account yet:** the spend ledger's account is created with its logic in SPA-39, not before it is needed.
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
| `gh-cost` | `dev-cost` | Reader and Cost Management Reader on the subscription; reads proofs and release manifests |

The role-assignment rights are limited to the platform's own roles and to service principals: AcrPull, Key Vault Secrets Officer and Secrets User, Monitoring Metrics Publisher, and the queue sender and processor. They can't name the platform's principals in advance (those are created with each window), so which principal receives a delegable role remains a matter of the reviewed workflows; Azure enforces the role and principal type.

### Before anything is billed

In order, each with the owner's explicit authorization:

1. **A read-only preflight:** region, quotas, providers, existing resources, and the month's cost so far. No spend.
2. **The bootstrap, priced, in one apply.** The stack creates the controls (identities, the budget and anomaly alert, the empty window group and its rights) and the persistent storage (state and data, cents a month) together, so they are authorized together. The authorization states the storage price, the budget amount in the billing currency with the conversion rate, the alert address, that the subscription can take the anomaly alert, and the exact reviewed plan. The budget counts only SPA's resource groups, so other projects sharing the subscription don't use SPA's headroom; the anomaly alert and the cost report still see the whole subscription, with other projects' spend shown as unattributed.
3. **Verify the controls before any window,** with nothing billed: the GitHub environments, secrets and variables, a first cost report, a reaper dry run on the empty window group, the nonterminal check finding no active window, and the state account's protection and the identities' scopes as created.
4. **Each window.**

## 2. GitHub configuration

**Environments:**

- `dev-infra` has the owner as required reviewer.
- `dev-plan`, `dev-migrate`, `dev-checkpoint`, `dev-reaper` and `dev-cost` deploy from `main` only.
- The reaper's and the cost report's environments have no reviewer: they run on a schedule.

**Repository secrets** (the Azure identifiers: not credentials, but as secrets they're masked in public logs):

- `AZURE_TENANT_ID` and `AZURE_SUBSCRIPTION_ID`. Terraform gets them as `ARM_TENANT_ID` and `ARM_SUBSCRIPTION_ID`, and the tenant is also the one directory allowed to sign in (`TF_VAR_entra_allowed_tenants`).
- `AZURE_CLIENT_ID_{PLAN,DEPLOY,MIGRATE,CHECKPOINT,REAPER,COST}`, from the bootstrap output.
- `SPA_DEPLOY_PRINCIPAL_ID`, `SPA_MIGRATOR_PRINCIPAL_ID` and `SPA_CHECKPOINT_PRINCIPAL_ID`: the identities' object IDs, from the bootstrap output. The first is `TF_VAR_deploy_principal_id`.

Every workflow that calls another passes its secrets on (`secrets: inherit`). A job output that contains a secret is dropped by Actions, so resource IDs pass between jobs with `<subscription>` in place of the subscription ID, and the steps that use them put it back (`scripts/window/subscription-ids.sh`).

**Repository variables:**

- `SPA_WINDOW_RESOURCE_GROUP`, `SPA_BOOTSTRAP_RESOURCE_GROUP` and `SPA_DATA_ACCOUNT`.
- `SPA_ADMIN_NAME`: `gh-deploy`'s Entra display name.
- `TERRAFORM_SETTINGS`: a JSON object (each release manifest records it) with:
  - the three `TF_STATE_*` values;
  - `TF_VAR_environment`, `TF_VAR_resource_group_name` and `TF_VAR_deploy_principal_name`;
  - the sign-in settings `TF_VAR_entra_api_client_id` and `TF_VAR_entra_spa_client_id`;
  - `SPA_WINDOW_RESOURCE_GROUP`.

  The settings are exported to job environments, which public logs show, so `terraform-setup` refuses them if they hold a subscription, tenant or principal ID.

**Environment secrets:**

- `PLAN_ENCRYPTION_KEY` (a random passphrase) in `dev-plan`, `dev-infra` and `dev-reaper`.
- `ALERT_EMAIL` (where the window's alerts go) in `dev-plan` only: the plan is the only step that needs it, since the apply uses the saved plan. The variable is sensitive, so plans show it redacted. It's never a setting or variable, because those are exported to job environments that public logs show; `terraform-setup` refuses them if they hold it.
- `SPA_PSEUDONYM_KEY` and `SPA_ENVELOPE_KEY` in `dev-infra` and `dev-checkpoint`. They are set in the window's vault by the open workflow, granted per secret, and never reach Terraform state.

**Image:** CI on `main` publishes the scanned, smoke-tested image to `ghcr.io/<owner>/supplier-payment-assurance:<sha>` with a build-provenance attestation. A window deploys only that digest, after `gh attestation verify`.

## 3. The database's network exposure

PostgreSQL has no private networking: Container Apps on the Consumption plan have no fixed outbound address, so the server's firewall allows "Azure services". That rule admits connections from any Azure service, including other tenants' and subscriptions', and doesn't guarantee that every GitHub runner can connect. It is a documented, owner-accepted limitation for this setup, which holds only synthetic data and lives a few days:

- password authentication is off: every login needs an Entra token for its own role;
- TLS is verified on every connection;
- the server is destroyed with the window.

In the authorized window, before anything relies on it: the runner's and the jobs' connections are tested, and a connection without a valid Entra token is shown refused. If a runner can't connect, a temporary firewall rule for that runner's address alone is added by the owner for that step and removed straight after, and its removal is verified. No permanent or broad range is added, and no other network infrastructure.

## 4. Open a window (`window-open`, owner-dispatched from `main`)

Inputs:

- the commit on `main`;
- `expires_at` in UTC (`YYYY-MM-DDTHH:MM:SSZ`), in the future and within 10 days. A re-run gives exactly the window's recorded expiry: it can't extend a window;
- `first_window`, set only when no checkpoint has ever been proved and no other window ever applied.

The steps, in order:

1. **Verify.** The commit is the one this run is from (the image and the workflow's own migration, restore and verification tooling are one revision), on `main`, its CI passed, and its image's attestation verifies. Deploying an older commit is a rollback (section 9).
2. **Epoch** (read from Azure before anything changes; any read error stops the run).
   - A new window gets a new UUID version 7.
   - A re-run reads the epoch back from the resources' `window_epoch` tag, keeps the recorded expiry, and keeps the image the window already runs or recorded in its release manifests.
   - A window that is active (ingress or job triggers) is refused: close it first.
3. **Phase.** Where a re-run continues, from the database (its relations and window state) and the window's records (`<epoch>/restore-source.json` and `<epoch>/restore-verified.json`, create-only), by `scripts/window/phase.py`:
   - `restore`: the database is empty;
   - `verify`: the pinned checkpoint was restored but not yet verified;
   - the verified-restore record counts only if it names this epoch and exactly the pinned source (epoch, generation, proof hash), with its time and run; a record that contradicts the pinned source, or a verified restore with an empty database, stops the run;
   - `start`: verified (or the first window), so it continues from `begin-restore`, which resumes;
   - anything else stops the run, including a window already OPEN, CLOSING or CLOSED in this epoch: that window is closed with `window-close`, never reopened.
4. **Cost gate.** A fresh cumulative cost report must allow the window (see section 7).
5. **Base apply.** Everything but the apps, with `activated=false`.
6. **Import.** The digest into the window registry, confirmed by digest. The keys go into the vault once, on the first run, granted per secret; a re-run finds exactly those versions and values or stops, so keys are never rotated silently under restored data.
7. **Apps apply.** The API and the jobs, running that digest. There is no ingress, and every job trigger is manual.
8. **Restore** (as the administrator; phase `restore` only).
   - Provisioning creates every runtime login NOLOGIN and maps the Entra principals.
   - The source is chosen and pinned before anything is restored: the newest proof by its own creation time, after every proof is read and checked (one unreadable proof stops the choice rather than falling back), unexpired, with its archive and manifest unchanged (`scripts/window/select_proof.py`). The first window instead asserts that nothing was ever proved.
   - The pinned checkpoint is downloaded once, its hashes checked, and restored into the empty database.
   - In every phase, the environment's keys must match the pinned checkpoint's fingerprints (or, for the first window, the fingerprints its source record pinned).
9. **Verify the restore** (as `spa_checkpoint`): counts, outbox state, forced row-level security and the catalog against the pinned proof's manifest (downloaded alone).
10. **Cut the checkpoint role:** NOLOGIN, then its sessions are ended, then a reconnect is proven refused. This runs whatever the restore or verification did. Then nothing may still run from an earlier attempt, and every runtime login is fenced again, before this run changes any state.
11. **Record the verified restore** (`restore-verified.json`): the resume evidence.
12. **Start state** (as the migrator).
    - The first window migrates to head; then `begin-restore` in this epoch, which resumes on a re-run.
    - Then the restore obligations and lease reconcile. In CP1 neither erasure or restriction obligations nor document expiry exist, so no obligation file can be produced (accepted as not applicable for CP1); the step is given an empty directory and refuses any file. That proves nothing about erasure: the staging retention and restore prunes still run, and a future feature that creates obligations must add a durable obligation store replayed on every restore.
13. **Startup** (as the administrator).
    - Qualify with no runtime login; enable the worker and dispatcher logins; qualify again.
    - Run the `startup` job once: the republish sweep in startup mode, a fixed command. It must succeed.
14. **OPEN:** the last state change.
15. **The API's login,** a second fresh cost gate, then the **activation apply**, which adds ingress and the job triggers.

**Re-running after a failure** continues from the phase above. It never restores twice, never verifies against a different checkpoint, and never drops or recreates the database. If the database holds something the records can't account for, the run stops; a reset is the owner's attended decision, made only when the window was never OPEN, no work was accepted, and the reset restores the same pinned, still-valid checkpoint (or is the authorized first window).

## 5. Close a window (`window-close`, owner-dispatched)

1. **Approval,** then a check that no proof exists yet for this epoch. A close re-dispatched after its proof was recorded stops: `teardown` finishes it.
2. **CLOSING.** No new runtime transaction is admitted.
3. **Deactivation apply:** no ingress, no triggers.
4. **Drain,** for at most 30 minutes: no API replica, and no job execution, probes included, in any state but Succeeded, Failed or Stopped.
5. **Cut every runtime login:** NOLOGIN, then sessions ended. A fixed probe job per identity then proves a real reconnect is refused for `spa_app`, `spa_worker` and `spa_dispatcher`. The scanner has no principal.
6. **CLOSED:** zero live leases first, and the transition itself refuses unless the cut holds.
7. **Checkpoint** (as `spa_checkpoint`): the vault's keys are checked unrotated first, and the dump's own environment must hold the same keys (by fingerprint); then the dump, the archive and manifest stored create-only.
8. **Restore-verify:** the same archive is restored into the scratch `spa_verify` by the administrator and verified as `spa_checkpoint`. This verifies the archive; it doesn't authorize any deletion.
9. **The checkpoint role is cut and `spa_verify` dropped,** whatever happened (a failure, an ambiguous result or a cancellation); a reconnect as `spa_checkpoint` is then proven refused, and the live inventory is read and must equal the state's.
10. **Proof:** only now is the deletion proof recorded, by the checkpoint writer, for the verified archive, with verification's own time, for that live inventory.
11. **Destroy:** as in the rules above.

A re-dispatched close before its proof resumes past the fence it already holds (CLOSING or CLOSED in the same epoch). A failure, a cancellation or an unknown before the proof means no proof and no destroy: the window stays up, attended, and an issue says what the run shows.

## 6. Teardown, the reaper and partial destroys

- **`teardown`** finishes a destroy that a close proved but didn't start or finish, with the same checks. There is no override.
- **`reaper`** runs hourly, in the operations queue.
  - For a window group still holding resources past `expires_at`, it deletes only on a proof for that epoch whose inventory equals the live resources; the destroy checks everything again immediately before applying.
  - Otherwise it opens or updates an escalation issue, every run. The issue says whether a destroy ran; a failed destroy may have deleted some resources.
  - It is best effort, not a cost cap.
- **A destroy that stopped partway** no longer matches its proof, so neither `teardown` nor the reaper will continue it. The attended recovery:
  1. Read the live inventory and preserve the run's evidence; report what is actually left, never "nothing deleted".
  2. It proceeds only with the original verified proof, unexpired; every surviving resource in that proof's inventory and tagged with the same epoch; nothing new or replaced.
  3. Reconcile state (as in section 9) so it matches what is left.
  4. A fresh destroy plan limited to those survivors, reviewed by the owner, applied only with the owner's explicit authorization.

## 7. Costs (`cost-report`, hourly, and the gates)

The report (C14, `scripts/cost/c14.py`, as `gh-cost`, read only) covers:

- month-to-date cost per resource and meter for the project's two groups, from a query by resource ID and meter (deleted resources included), and the rest of the subscription's spend as one unattributed total. The report is public, so resources appear as group and name, with no subscription, and another project's resources are never named;
- the billing currency, the newest usage day (the query reaches three days back early in a month, without counting those days' cost), and any value the API didn't report (unknown, never zero);
- the Container Apps management meter: any positive quantity stops new windows and is escalated, to close attended and price the fallback;
- billed window days this month, cumulative across windows, from the release manifests (at most 10);
- Container Apps replica-seconds this month: job executions' start and end times (counted from the month's start) plus the API's per-minute `Replicas` metric, from this window's app's creation. A minute with no sample counts at the app's limit of one replica, never zero; an impossible value is unknown. Container Apps keeps only each job's 100 most recent executions, so the report runs hourly and keeps a ledger between runs (the newest `c14-ledger-<month>` artifact from this repository's `main` only). Anything that can't be known (a full listing newer than the ledger that doesn't reach back to the month's start, an unreadable metric, a window whose final snapshot was incomplete or missing) is recorded in the ledger and stays unknown for the rest of the month: a later report never clears it. Every destroy first takes a final usage snapshot (measurement only), and a window is final only if that snapshot and everything before it were complete;
- resources past their expiry, and checkpoint notices 7 days and 1 day before expiry for the owner's recorded disposition;
- checkpoint blobs, versions and soft-deleted copies kept past their deadline: 35 days from the checkpoint's own creation (its manifest), plus one day for a soft-deleted copy. Upload time and the lifecycle policy's delay don't extend it; a checkpoint whose creation can't be read is reported as unknown. The owner records each disposition (and each 7- and 1-day notice) in the weekly entry and verifies the purge; an expired checkpoint is never restored or renewed.

**The gates.** A window opens, and is activated or reactivated, only on a fresh report that knows everything and leaves room: under 640,000 replica-seconds, no management charge (a missing management-meter value or currency is unknown, not zero), and within 10 billed days in every month the window touches. Window days run from each window's first apply attempt (recorded before the apply starts) to its destroy, so a failed apply or one crossing midnight is counted; a window with an attempt but no resources, no destroy and no failed-and-empty record (the runner died between them) is unknown; the others still count. Reconciling it is an attended owner decision, recorded with the evidence that nothing existed. **At 640,000 (80% of 800,000), or when usage is unknown, or when the report itself fails** while a window is active, the report deactivates it (no ingress, no triggers) after the owner approves, in the operations queue, then confirms ingress and triggers are off. The owner stops the window by hand if that approval can't wait. Nothing restarts without measured headroom, and the close's own cost is measured against what is left (E4). A report's schedule and an approval's latency are no cap: the attended timed stop remains.

**A report that can't be made** (a failed Azure CLI call, or incomplete data) is UNKNOWN, never a pass:

- It shows only a classified cause: throttled, unauthenticated, forbidden, not found, rejected, service error, network or unclassified, with the HTTP status when known. It never shows the CLI's own text, which can hold identifiers or request bodies.
- It has no stop value, may not open a window, and writes no ledger, so the last valid ledger stays the newest.
- Whether a window exists comes only from an unfiltered read of the window group itself. Only an empty array, read successfully, means no window. Resources without one window's `window_epoch` and `expires_at` are refused and escalated, never taken for absent, and a malformed read is UNKNOWN.
- The workflow takes a status only when it's complete and agrees with the exit code: 0 or 1 for a measurement (a snapshot always 0), 2 for a failure. Anything else is UNKNOWN, and a ledger is uploaded only after a valid, completed measurement or snapshot.
- Its caller treats it like the stop line while a window may be live. A window group read successfully and found empty is no window for the cost report and the nonterminal check; close, teardown and maintenance still refuse it.

Anything needing action fails the run and opens or updates an issue. If the schedule doesn't run, the owner checks costs manually that day and records it in the weekly entry.

**Nonterminal rows (owner-approved attended alternative to an alert).** `nonterminal-check` runs every 15 minutes. While a window is active, the scheduled sweep (not the probe job) must have succeeded in the last 20 minutes, its own summary line must be in the log (no line is unknown, never "fine"), and the log must show no outbox row nonterminal for more than 45 minutes and no failed check. For 20 minutes after an activation the first sweeps are still due: the owner is attending it (the sweep's own lines, from the dispatcher's metadata-only read: counts, no payload or tenant). A breach or an unknown opens an issue at once. Lost coverage also deactivates an active window after the owner's approval. No unattended active operation without this coverage: if the owner can't attend, the window is closed (below). It costs runner minutes and log queries within the workspace's free allowance. The failed-sweep alert and the close's drain don't replace it. The log table's column names are confirmed in the window.

**The attended fallback (`outbox-age`, owner-dispatched).** The sweep's log lines are advisory. Positive evidence of coverage comes from this check:

- It's bound to the deployed window: `window-context` gives the epoch, and the database's window must be OPEN in that epoch.
- It runs as `spa_migrator` (`gh-migrate`, `dev-migrate`), over the window's usual connection, in one read-only transaction.
- It reads each tenant's live outbox rows under the ordinary row policy: their count, those over 45 minutes, and the oldest age. Aggregates only, from fixed statements, bounded by the role's statement limits and 60 seconds in all. A row is overdue if the count finds it or the oldest age, taken at the end of the read and rounded up, is past 45 minutes.
- Each completed check leaves its evidence (`outbox-age-<epoch>`). The next check takes only the newest left by this workflow on `main`, and validates all of it (window, times, counts, and a result that follows from them) before measuring from it. Evidence from elsewhere, or an artifact without its file, is UNKNOWN. Checks run one at a time: a dispatch during a run waits its turn.

How it's run:

1. **Qualification, before activation.** While the activation apply waits for its `dev-infra` approval, the window is OPEN but not active. The owner dispatches the check once: it must complete as `qualified` (identity, connection, row policy and the read itself work, and nothing is overdue). The activation isn't approved otherwise.
2. **Baseline.** Coverage runs from the activation, read from what is deployed: the earliest last change among the API with ingress and the jobs with a trigger (`window-context`, `active_since`). The first check must observe within 15 minutes of it; an unreadable activation time is UNKNOWN. Evidence from before the activation, the qualification included, doesn't count toward it.
3. **Cadence.** The owner dispatches it every 10 minutes while the window is active. The 15-minute limit applies between actual observations (the database's clock), from the previous check's first read to this check's last, so queueing and setup time count against it, not dispatch times.
4. **UNKNOWN, never a fresh start.** Missing previous evidence after the first 15 minutes, a gap, out-of-order or unusable evidence, a failed check, a line or evidence file that doesn't match this window, or a completed check whose evidence wasn't uploaded (`incomplete`).

An overdue row or an UNKNOWN opens or updates the issue. **The owner's response:** for UNKNOWN, dispatch the check again at once, and record the interval that wasn't covered in the issue; a later completed check measures from the last real observation, so the gap stays on record. For an overdue row, investigate the dispatcher and the row's tenant at once. If either can't be resolved while attended, or the owner has to leave, close the window.

**Deactivation and reactivation.** A window is deactivated by `window-close` (its step 3), by the cost report's stop, by `nonterminal-check` on lost coverage, and inside `maintain`. Only `maintain` reactivates, and only the window it deactivated itself, on a fresh cost report. There is no owner pause and resume: a window deactivated any other way isn't reactivated, it's closed. To confirm a window is off outside a close (whose drain confirms it), dispatch `outbox-age`: it reads ingress and triggers from what is deployed, and with neither it runs as the qualification, not an active check (a state it can't read is UNKNOWN). So each window's active period runs from its activation to its close, attended throughout; work that spans days uses one window a day, each restored from the previous one's checkpoint.

## 8. Hosted maintenance (`maintain`)

One stage's `spa.db.maintain --hosted`, after a `dev-infra` approval, in the operations queue:

1. The window is deactivated if it was active, and confirmed quiet: no ingress, no triggers, nothing running, and the live epoch equal to the state's.
2. Maintenance runs once, as the migrator, with the target taken only from the deployment outputs.
3. A window that was active is reactivated only on a fresh cost report with headroom.

Any failure leaves the window deactivated, attended. There is no retry.

## 9. State recovery (TF-03) and rollback (TF-04)

**Recovery takes the newest valid state forward, never an older one back:**

1. Pause writers: disable the window workflows and wait until no run is active or waiting.
2. Confirm the lease. If a holder is still running, wait for it. If the lease is held with no holder running, stop and escalate: it is never broken.
3. Preserve: copy the current state blob and its recent versions aside, untouched.
4. Choose the newest valid state: the version with the highest serial in the current lineage that parses and whose resources match the live inventory and the latest release manifest.
5. If that isn't the current version, restore it under the lease: acquire the blob lease, copy the chosen version over the current blob, release the lease. Nothing uses `state push` or rewrites lineage.
6. With the lease released, run a fresh plan from the latest release manifest's configuration commit and inputs; it must converge (import or reconcile what Azure has that state lacks).
7. Re-enable the workflows.

A partial apply is recovered the same way. Rehearsals use an isolated resource group under their own explicit state key, never the window's state.

**Rollback** (TF-04) is its own reviewed procedure, never a normal open: it starts from the previous approved release manifest and the latest valid state, and its configuration commit, inputs, image digest and tooling go through a reviewed plan; nothing is applied that the reviewer hasn't seen. A normal open deploys only the commit it runs from (`scripts/window/same-revision.sh`).

## What isn't proven until the authorized window

These are proven only on Azure, in an authorized window, before anything relies on them:

- Entra sign-in and NOLOGIN refusal for each principal; `BYPASSRLS` for the checkpoint role; TLS to the server;
- the database's network exposure as described in section 3, with the connection and refusal tests;
- that the custom deployer and reaper roles, the plan identity's secret listing, and every data-plane grant cover what the workflows do, without widening;
- the failed-sweep metric's name; the `Replicas` metric and job execution listing used for replica-seconds;
- the Cost Management query's live response (columns, paging, units);
- that nothing Azure adds on its own makes the live inventory differ from the proved one;
- every hosted gate: TF-01 to TF-05, the hosted performance and concurrency gate, A1 billing.
