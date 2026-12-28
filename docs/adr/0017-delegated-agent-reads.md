# ADR 0017: Delegated agent reads

**Status:** Accepted design; the read path is implemented and tested offline, and hosted runs on synthetic cases have used it.

## Context

An investigation runs on the worker, long after the analyst asked for it. The agent may show a model only what that analyst can see at the moment of each read, from the case revision the run is pinned to. A rights check in one transaction followed by a read in another leaves a gap in which a revocation can commit. The worker connects as one database identity, and a second login identity was declined earlier for its operational cost.

## Decision

- **One short transaction per read.** Every agent read happens in a single READ COMMITTED transaction on a small cache-off engine:
  - the requester's live memberships are locked `FOR SHARE` for the whole transaction;
  - the case status, head revision, class and current build are checked in one statement;
  - the transaction then becomes read-only and switches to a read-only agent role whose only grants are three security-barrier views;
  - whole-case provenance is attested before any row is read;
  - the pinned, insert-only rows are read, the transaction rolls back and the connection is reset with `DISCARD ALL`.
- **READ COMMITTED, not REPEATABLE READ.** The window admission check waits on a lock. Under REPEATABLE READ its snapshot would predate the wait, so a window transition committing during the wait would be missed.
- **Binding at run start.** The binding takes the values the runner actually holds:
  - its run id;
  - the lease generation it passed to the ledger takeover;
  - the exact takeover result, which must be `STARTED`.

  The run id derived from the locked investigation row must equal the caller's.
- **Ledger checks.** A run authority reads the ledger's run row. That row must be `RUNNING` for this run, tenant, outbox and lease, and its ledger generation must equal the takeover's. The run's original dispatch deadline is checked again after every lock wait and before anything is released; a repeated takeover never restarts it.
- **Binding runs the full agent phase.** It goes through the read-only switch, the role, the assertions and the whole-case provenance check without running a tool template. A mixed-provenance case is refused at binding, before any tool.
- **The case header is checked, never read later.** The model sees the status checked at the head statement. Every later read and recheck compares tenant, case, head revision, status and current build again, and a change ends the run.
- **Recheck before protected steps.** The same lock and head check, without a read, runs before screening, before each model dispatch and before publication. No lock is held across a provider call.
- **Screening right is derived per case.** It is on only when the case is SCREENING and the requester holds the screening permission now. Every row's class must equal the pinned case's.

## Consequences

- A revocation committed before a read refuses it. A revocation that waits behind a read takes effect at the next read or recheck. A request already sent to a provider can't be recalled; nothing later is sent or published.
- Code running as the worker could still leave the agent role. The per-transaction assertions catch misuse, not compromise. This remains the accepted cooperative boundary.
- Rejected: a run-start snapshot of rights only; holding locks across model calls; a separate login identity and pool.
