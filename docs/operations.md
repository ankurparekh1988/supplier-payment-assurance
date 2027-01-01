# Operations

Running the local stack, its tests and its jobs from a checkout. Start with
[getting started](../README.md#getting-started); for Azure, see [deployment](deployment.md).

## The local stack

The stack provisions the database roles and runs migrations as one-shot services before
the API starts, on new and existing volumes alike; the API connects as the unprivileged
`spa_app`. Open <http://127.0.0.1:8000> for the status page and `/docs` for the API.
Sign-in is off by default: its routes return 503 and the page says it isn't set up.

## Signing in locally

The image is built without the web client's Entra identifiers, so the page on port 8000
always says sign-in isn't set up, even when the API's settings are filled in. To sign in,
run the web client from its dev server.

You need an existing Entra registration already configured for this app, with
`http://localhost:5174/` registered as a redirect URI (`web/vite.config.ts` pins that
port), and a permitted test user. The API returns 403 to anyone without a live membership
in the local database.

1. Set the API's four [sign-in settings](security-model.md#configuration) in `.env`, then
   start the stack with `docker compose up --build`.
2. Copy `web/.env.example` to `web/.env.local` and fill in all three public identifiers:
   the directory, the web (SPA) client and the API client. Git ignores `.env.local`.
3. From `web/`, run `npm ci`, then `npm run dev`.
4. Open <http://localhost:5174/>. The dev server proxies `/api`, `/ready` and `/health` to
   the API on port 8000.

To read a hosted run's draft instead, set all four of `SPA_DEV_API` (the API's
`https://…azurecontainerapps.io` origin), `SPA_DEV_AZURE_SUBSCRIPTION`,
`SPA_DEV_RESOURCE_GROUP` and `SPA_DEV_API_APP` before `npm run dev`, signed in with `az`.
The dev server reads that app's ingress from Azure and starts only if `SPA_DEV_API` is
exactly it. It checks certificates, rewrites the host and turns any redirect into a 502, so
the bearer token goes nowhere else.

## Tests

Integration tests run when `SPA_TEST_DATABASE_URL` names the administrator of a
**disposable**, local PostgreSQL 16 cluster and `SPA_TEST_CLUSTER_DISPOSABLE=1` confirms
it: the suite creates its own databases and resets role passwords. It checks the opt-in
and a loopback host before connecting, refuses URL query parameters (they can redirect
the connection), and refuses a cluster that holds anything else. Queue tests need
`SPA_TEST_QUEUE_CONNECTION=UseDevelopmentStorage=true` and accept nothing else.
Optional local hooks: `uv run --locked pre-commit install`.

The review screen's browser tests use the same disposable cluster, through a test-only
launcher that signs people in with a local key:
`cd web && npm ci && npm run build:e2e && npm run build:nocfg && npm run test:review`.

## Background jobs

Background jobs run from a checkout against the same stack, each as its own login
(set the optional worker and dispatcher passwords in `.env`, then
`SPA_DATABASE_URL`, `SPA_QUEUE_CONNECTION=UseDevelopmentStorage=true`,
`SPA_ENVELOPE_KEY` and `SPA_WINDOW_STATE=local-open`):
`uv run python -m spa.jobs consume`, `dispatch` or `prune`.

## Council data

**Council data** is processed one job at a time, each as the worker login (set
`SPA_LOCAL_WORKER_PASSWORD` in `.env`; ingestion fetches from Data Mill North). A job
that finds a table it writes in the stale-statistics state exits with status 3 and names
the stage. The table owner then runs `maintain` for that stage and the job is run again:

```bash
set -e                     # stop at the first failure
TENANT=00000000-0000-0000-0000-000000000000    # your tenant's id
docker compose stop api    # maintenance refuses while an application login is connected
set -a; . ./.env; set +a    # the local passwords, into this shell only
export SPA_MIGRATOR_DATABASE_URL="postgresql+asyncpg://spa_migrator@127.0.0.1:${SPA_LOCAL_DB_PORT:-5432}/spa"
export SPA_MIGRATOR_DATABASE_PASSWORD="$SPA_LOCAL_MIGRATOR_PASSWORD"
maintain() {               # the owner's VACUUM (ANALYZE) of one stage's tables, verified
  uv run python -m spa.db.maintain --stage "$1" --target "127.0.0.1:${SPA_LOCAL_DB_PORT:-5432}/spa"
}
maintain normalize         # an existing database: ingestion also normalizes
docker compose run --rm jobs ingest leeds --tenant "$TENANT" --period 2026-09 --no-resolve
MANIFEST=00000000-0000-0000-0000-000000000000  # the version's id, from the ingest log
maintain resolve
docker compose run --rm jobs resolve --tenant "$TENANT" --manifest "$MANIFEST" --no-detect
maintain detect
docker compose run --rm jobs detect --tenant "$TENANT" --manifest "$MANIFEST" --no-cases
maintain cases
docker compose run --rm jobs cases --tenant "$TENANT"
```

`maintain` accepts only a loopback target that the configured connection names exactly
(an explicit port and no URL query parameters, which could redirect it). That binds the
local configuration, not the server's identity. It checks that it is the schema's owner
(and nothing more privileged) on this code's schema, and that no application login is
connected; then it verifies that each table was vacuumed and analyzed and that none is
left in the stale state. Run nothing else against the database meanwhile. Ingestion stages and normalizes the month; `--no-resolve`, `--no-detect` and
`--no-cases` stop the jobs chaining into the next step. A case build stopped between
batches stays open until its publication deadline passes (`cases` reports it in
progress), then the next run completes it.
To retry a version that wasn't normalized, run `maintain normalize`, then `normalize --tenant
"$TENANT" --manifest "$MANIFEST" --no-resolve`. `resolve --limit N` resolves the tenant's
oldest unresolved versions, and `detect --tenant "$TENANT"` detects the oldest current
versions without a current run (`--from-period YYYY-MM` resumes after a refusal).
Without the flags, one job chains every step, and stops at the first step that needs
maintenance.

## Supplier identity

Companies House checks run on demand, as the worker, with your own free API key in
`.env` (`COMPANIES_HOUSE_API_KEY`). Nothing runs them on a schedule, and the hosted
jobs don't run them.

```bash
docker compose build api   # the jobs image is the API image
docker compose run --rm screening company search --tenant "$TENANT" --all --capture /captures/run1
docker compose run --rm screening pending --tenant "$TENANT"
docker compose run --rm screening company verify --tenant "$TENANT" --supplier "$SUPPLIER" --number 01234567
docker compose run --rm screening company unlink --tenant "$TENANT" --supplier "$SUPPLIER"
```

`--all` searches every supplier with a company legal form that has never been linked;
a supplier without one is refused before any request. `verify` shows the company's
profile and links only when you answer `y`. `pending` lists each supplier still waiting,
with its reason, then the counts. Request limits are the `SPA_SCREENING_*` settings in
`.env.example` (lower them freely; searches read at most five pages). If Companies
House answers 429, the run stops, says how many suppliers it didn't search, and exits
3; nothing is retried.

`--capture` keeps every request and response under `./captures`, which git ignores. The
key is never written there. Before any of it is committed as a test fixture, scrub it:
`uv run python -m scripts.screening.scrub_capture captures/run1 tests/fixtures/screening/companies_house/live`
keeps only statuses, types and dates, with synthetic names, numbers and addresses, and
the replay tests then run on it offline.

## Sanctions screening

Download the UK Sanctions List XML and the schema GOV.UK publishes with it into
`./captures` yourself (nothing here fetches it), then load it and screen, as the worker:

```bash
docker compose run --rm screening list load --file /captures/uksl/UK-Sanctions-List.xml --schema /captures/uksl/schema.xsd
docker compose run --rm screening screen --tenant "$TENANT" --all
docker compose run --rm screening screen --tenant "$TENANT" --supplier "$SUPPLIER"
docker compose run --rm screening pending --tenant "$TENANT"
```

`list load` validates the file against the schema (or, with `--no-published-schema`
when none is published for it, only the required fields) and refuses any document type
declaration. A valid file newer than the last version becomes the active list; the
same file again changes nothing if it still validates (failing, it is a failed
attempt); a file not newer than the last version is refused
unless it is that version's own file. An invalid file is recorded as a failed attempt,
and screening reports `LIST_INVALID` until a valid file loads: an older list never
comes back by itself. It exits 1 when the file fails or is refused.

`screen` scores every spelling of each supplier against every name on the active list
with the `screen-name/2` rule (`screen-name/1`, except that a single-word name is
compared whole, so a word contained in a longer name doesn't score 100) and prints counts by result, never names; for one
supplier it also prints each hit, with the payments made on or after the entry's date
of designation, and an officer's or PSC's role. For each supplier with a verified
company it reads that company's officers, PSCs and PSC statements once per run, shared
by every supplier linked to it (up to five pages each, within the same request limits),
and screens every active one: a person against listed individuals, corroborated by
birth month or nationality, a company against listed entities by registration number
only (the lists give no registered office). A register read in part or repeating
itself, no officer list, a party with no usable name, a PSC that exists but isn't
identified or confirmed, or a failed read leaves the related check `NOT_SCREENED` with
its reason; matches read before a failure keep their cases. Only a supplier whose every
applicable check completed with no hit is `NO_MATCH`. After a 429 nothing more is sent: the run finishes with the
remaining related checks not screened, says how many, and exits 3. `--capture` works
here too, and the scrub also covers officers, PSCs and statements. A run refuses to
write, and exits 1, if a list
was loaded while it scored: run it again. `pending` adds each supplier not yet screened
against the active list: with `NO_ACTIVE_LIST` or `LIST_INVALID` while no list is
active, otherwise `DIRECT_NOT_RUN` until it has been screened against that list, and
`RELATED_NOT_RUN` (or the last failure's reason) until its related check completed
against that list for the company it is linked to now.

Compliance reviewers see the cases under **Supplier screening** in the app: Strong and
Possible apart, the evidence and the supplier's open checks; payments since the
designation are in `screen --supplier`. The app doesn't judge a match: compliance checks
it against documents and other sources, then records Confirmed or False positive with a
comment, after a fresh sign-in. A decision never changes a screening result, and a later
run with changed evidence reopens the case.

The scrubbed list fixture is made the same way as the Companies House one:
`uv run python -m scripts.screening.scrub_uksl captures/uksl/UK-Sanctions-List.xml captures/uksl/schema.xsd tests/fixtures/screening/uksl/scrubbed-list.xml`
keeps twenty designations' structure and replaces every value.


## Procedure rules

The rules command runs from a checkout as the worker (`SPA_DATABASE_URL` for `spa_worker`):

```bash
uv run python -m spa.rules load
uv run python -m spa.rules index --max-usd 0.01 --dry-run    # the plan only; no call
uv run python -m spa.rules index --max-usd 0.01
uv run python -m spa.rules benchmark --report rules-benchmark.json
uv run python -m spa.rules export-embeddings --file rule-embeddings.json
uv run python -m spa.rules import-embeddings --file rule-embeddings.json
```

`load` inserts each corpus file under `src/spa/corpora/rules` once; running it again
changes nothing, and a version already loaded from a different file is refused. `index`
embeds every clause, topic query and benchmark question without a stored embedding, in
calls of at most 32 texts so each response stays well inside the 1 MiB response limit.
It prints the plan first: each call's reservation and their total, in micro-dollars. If
the total is over `--max-usd` it sends nothing. Each call is also checked on its own
against the month's `retrieval_index` direct purpose. For the current corpus (207 texts)
the plan is 7 calls reserving 1,737, 2,156, 2,349, 1,940, 710, 308 and 136, a total of
9,336 (about US$0.0093). Calls run in order, and each call's vectors are stored before
the next is sent. Between calls it waits `--pause-s` seconds (default 60; 0 to 3600): the
embeddings deployment allows 10,000 tokens a minute and the largest call is an estimated 3,700,
so the seven calls take about six minutes. The first refusal stops the run with exit 1: earlier calls stay
stored, and nothing is retried. Running it again embeds only what is still missing.

It needs live AI settings and a spend ledger whose month allows the `retrieval_index`
purpose. From a checkout, set `SPA_AI_CREDENTIAL=azure-cli` and `SPA_LEDGER_AUTH=entra-cli`
to sign in as yourself, and leave `SPA_AI_AZURE_CLIENT_ID` and `SPA_AI_AZURE_TENANT_ID`
unset: they name a managed identity and are refused with the CLI credential. Your
sign-in needs its own role on the AI resource.

`benchmark` first checks its inputs and refuses, with exit 1 and nothing scored, unless
the versions in force for Camden on 23 November 2026 are exactly the two frozen files and
every eligible clause and every question has an embedding from the same model. The report
also counts the topic queries' embeddings. It then runs the 62 frozen questions through
keyword and hybrid ranking on the stored rows. It tunes the fusion constant on the 24 development questions, decides on the 38
held-out ones and reports hits at 5, mean reciprocal rank and latency. Hybrid is chosen
only when its held-out hits at 5 are strictly higher. The decision is a report, not a
switch: retrieval stays `SPA_AGENT_RETRIEVAL=keyword` until someone changes the setting.
To switch to hybrid, set `SPA_AGENT_RETRIEVAL=hybrid` and set `SPA_AGENT_RRF_K` to the
report's `development.chosen_rrf_k`. A worker set to hybrid won't start while any topic
query is missing its embedding.
`export-embeddings` writes a replay file with hashes, the model name and vectors, and no
clause text. `import-embeddings` checks each entry against the loaded clauses before it
stores anything.
