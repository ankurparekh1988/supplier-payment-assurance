# Architecture decision records

Short records of the decisions that shape the system. Status distinguishes **accepted design** from **implemented**.

| ADR | Decision | Status |
| --- | --- | --- |
| [0001](0001-modular-monolith-with-ports-no-repository-layer.md) | Modular monolith with ports, no repository layer | Accepted; package boundaries implemented |
| [0002](0002-row-level-security-as-defence-in-depth.md) | Row-level security as defence in depth | Accepted design (planned) |
| [0003](0003-transactional-outbox-storage-queue-and-a-direct-python-worker.md) | Transactional outbox, Storage Queue and a direct Python worker | Accepted design (planned) |
| [0004](0004-durable-spend-ledger-for-every-metered-call.md) | Durable spend ledger for every metered call | Accepted design (planned) |
| [0005](0005-postgresql-hybrid-retrieval.md) | PostgreSQL retrieval over plain arrays | Accepted; keyword default until measured |
| [0006](0006-one-model-no-routing-a-limited-same-model-judge.md) | One model, no routing, a limited same-model judge | Accepted design (planned); processing location amended by 0016 |
| [0007](0007-azure-container-apps-consumption-with-a-defined-fallback.md) | Azure Container Apps (Consumption) with a defined fallback | Accepted design (planned) |
| [0008](0008-separate-clamav-scan-job.md) | Separate ClamAV scan job | Accepted design (planned) |
| [0009](0009-fresh-authentication-for-sensitive-actions.md) | Fresh authentication for sensitive actions | **Pending:** strategy confirmed by the Entra token capability check in the identity work item |
| [0010](0010-uk-sanctions-list-ingested-as-xml.md) | UK Sanctions List ingested as XML | Accepted design (planned) |
| [0011](0011-the-lease-lives-on-the-outbox-row.md) | The lease lives on the outbox row | Accepted design (planned) |
| [0012](0012-window-checkpoint-and-restore.md) | Window checkpoint and restore | Accepted design (planned) |
| [0013](0013-generation-specific-blob-names.md) | Generation-specific blob names | Accepted design (planned) |
| [0014](0014-ledger-conservation-and-evaluation-slots.md) | Ledger conservation and evaluation slots | Accepted design (planned) |
| [0015](0015-trusted-evaluation-gate-and-attestation.md) | Trusted evaluation gate and attestation | Accepted design (planned) |
| [0016](0016-global-standard-for-generated-demo-data-only.md) | Global Standard for generated demo data only | Superseded by 0020 |
| [0017](0017-delegated-agent-reads.md) | Delegated agent reads | Accepted design; read path tested offline and used in hosted synthetic runs |
| [0018](0018-sealed-evidence-and-model-visible-citations.md) | Sealed evidence and model-visible citations | Accepted design; seal, manifest and citation validator (0019) built and tested offline |
| [0019](0019-typed-case-file-draft.md) | A typed case-file draft, rendered by the server | Accepted design; built and tested offline, fake by default; no live draft accepted yet |
| [0020](0020-model-input-synthetic-or-open-licensed-published-data.md) | Model input: synthetic data or one case of open-licensed published data | Accepted design; check tested offline, no published case sent |
