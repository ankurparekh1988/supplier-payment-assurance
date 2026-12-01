# CI evidence: background work

These results are copied from the job logs of
[CI run 46750913781](https://github.com/ankurparekh1988/supplier-payment-assurance/actions/runs/46750913781),
which tested revision `0d79094` on GitHub Actions (`ubuntu-24.04`, 2026-12-01). Nothing here
is estimated. Later documentation-only commits are covered by their own CI runs.

The queue tests use the Azurite emulator (the same pinned image as `compose.yaml`, bound to
loopback). They prove the worker's and dispatcher's rules against the Storage Queue
protocol, not behaviour in a deployed Azure account. No Azure resource was used.

| Gate | Result |
| --- | --- |
| Python tests | 1038 passed, none skipped |
| Database integration (PostgreSQL 16) | 304 tests, each run as a real login role with a random password per run. By area: sign-in and sessions 50, isolation 37, conformance 32, worker 35, dispatcher, poison and retention 24, migrations 22, constraints 21, template behaviour 17, bootstrap 17, audit 17, replay and fail API 16, context 8, provisioning 8 |
| Queue integration (Azurite) | 7 tests: round trip without extra encoding, visibility, receipt replacement, a missing queue on send, hide and delete (never a lost receipt), an unreachable queue, emulator-only connection. One unit test: a result that arrives after its deadline is unknown, not success |
| Signed envelope | 34 unit tests: the pinned canonical form and signature input, rejection by reason, size limits at their exact boundaries, and a change to any signed field |
| Outbox rules | 89 unit tests: every window state × run mode × job for the startup gate, unknown states, modes and jobs refused, actor checks, lease loss, the receive loop asking the gate first, queue calls only after the commit, and a DEAD transition acknowledged only when made. 3 more for the jobs' exit status |
| Permission matrix | Every role × permission pair, including `outbox.recover`, checked against an independently written expected table |
| Static checks | Ruff, strict mypy (106 source files), 4 of 4 import contracts kept (Azure SDK and aiohttp confined to adapters) |
| Python dependency audit | pip-audit `--strict` against OSV: no known vulnerabilities |
| Web | Lint, type check and build pass; `npm audit --audit-level=high`: 0 vulnerabilities |
| Secret scan | Self-test passes; full history (28 commits), no leaks |
| Image vulnerability gate | Trivy 0.76.2: no fixable HIGH or CRITICAL findings |
| Image, informational | 53 HIGH findings in Debian base packages with no fix available; reported, not suppressed |
| Image smoke | Migrations apply; the API holds only its own settings and connects as `spa_app`; outage and recovery; browser checks pass |

## What the background-work tests establish

- **Effects happen once in the database, not once on the wire:**
  - A worker killed mid-handler, a lost queue receipt, and a fast-path send duplicated by the sweep each leave a single effect.
  - Only one external attempt is in flight per lease. A stale owner can't renew, send or commit after another worker takes over, and one that lost its lease while preparing never reaches the handler's writes or its refusal hook.
  - The final transaction locks the business rows before the outbox row: while a business row is held elsewhere, the worker waits without having locked the outbox row (two real transactions).
  - A rolled-back insert publishes nothing; a failed or unknown send records only its attempt time.
- **Uncertain outcomes are retried, not counted:**
  - A commit whose outcome is lost, whether it committed or not, at four recorded failures, records no fifth failure, makes nothing DEAD and doesn't acknowledge the message.
  - Only a failure the handler reports on purpose counts, once, after its rollback. A real business-row lock timeout and a real statement timeout at four failures, and a failed lease renewal before an outside call, are each retried: nothing counted, nothing acknowledged, and the effect never applied.
  - A row left at five failures by a crash waits for a live lease, then becomes DEAD with its obligation before the message is acknowledged.
- **Messages are checked, not trusted:**
  - A bad signature or a tampered field changes nothing.
  - A signed envelope for another tenant finds nothing; a signed mismatch is audited from the stored row.
  - A pruned or unknown row is rejected, and an unknown handler never runs or reports success.
- **Who caused the task still matters:**
  - Membership is re-checked before preparation and again inside the effect transaction.
  - Revocation during preparation prevents the effect and ends in a safe terminal outcome.
  - The same oid in another directory is not the actor; services run only their own task types.
  - The worker locks membership rows but can't update them.
- **The window gate:**
  - A closed window starts no work: nothing is received, validated or deleted.
  - A window that closes between reading the row and taking the lease takes no lease and acknowledges nothing.
- **Failures and dead tasks:**
  - Five recorded failures make a task dead with one poison obligation. Delivery counts alone never do.
  - Dead and success racing finish correctly in both orders.
  - An obligation from an older generation never poisons a replayed task.
- **Dispatcher:**
  - It reads metadata only and never sweeps a live lease.
  - Eligibility is re-checked just before each send: a row leased while it waited in the page is never sent.
  - Rows that keep failing don't hold the head of the queue: the next run publishes the rows behind them, and the failing ones are retried later. Poison obligations page past one page and rotate the same way.
  - Three failed sends in a row stop the run and fail it as a queue outage.
  - A lost fast path is recovered by the sweep on time. A publication marker needs the same snapshot it was read with, and a late marker changes nothing.
  - Duplicate checks in one tenant never suppress another's.
  - Marking a poison obligation locks its row first, and holds nothing on the obligation while it waits.
- **Replay and fail (`outbox.recover`):**
  - Admins only, with a fresh sign-in; a revoked admin can no longer recover.
  - Another tenant's task returns 404; a repeated or stale request returns 409; replay after success is refused.
  - Fail never touches a live lease, and a fail based on a view from before a lease was taken (even one that expired without a failure) returns 409. Counts must be strict integers.
  - A closed window refuses recovery.
- **Retention:**
  - Rows age from their terminal time, at the 45-day boundary, and stay while any obligation remains.
  - Pruning stays within each tenant, and a message for a pruned row is rejected.
  - A row another transaction holds is skipped, with its obligation, until the next run.
  - The migration that adds terminal time refuses to run over existing terminal rows rather than guess their age.
