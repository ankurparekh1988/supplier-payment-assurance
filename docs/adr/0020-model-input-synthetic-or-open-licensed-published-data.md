# ADR 0020: Model input: synthetic data or one case of open-licensed published data

**Status:** Accepted design; the check is implemented and tested offline. No published case has been sent to the model. Supersedes [ADR 0016](0016-global-standard-for-generated-demo-data-only.md).

## Context

ADR 0016 placed the chat model on GPT-5.4 mini (`2026-03-17`) Global Standard in a UK South resource and let it see generated data only. The deployment stands: it is the current model with the tool support the agent needs, scheduled to retire on 21 September 2027. The UK South regional options are older models due to retire sooner, and there is no UK data zone. Microsoft's guidance is to start with Global Standard unless a specific residency requirement applies, and this project has none: UK GDPR doesn't require UK-only processing. Covered data at rest stays in the UK geography; only inference may run elsewhere. Microsoft doesn't use prompts or outputs to train its models.

The payment data that matters is already public. Councils publish historical supplier-payment files under the Open Government Licence v3.0, and each source's licence is recorded in [data sources](../data-sources.md). Keeping that data from the model left the AI path unable to do the work it exists for.

## Decision

- **Eligible input:** a case that is wholly `SYNTHETIC` (generated, licence `synthetic`), or wholly `PUBLISHED`: every payment, and every linked credit, from a manifest recording the Open Government Licence v3.0 with an `https` evidence page. Migration 0012 already classifies each payment this way.
- **Refused before the affected reservation or send:** `MIXED` and `UNKNOWN` cases, any row whose class differs from its case's, free text, and anything that isn't one of the fixed prompts from the worker. Private, live, unpublished, unlicensed and special-category data have no eligible class.
- **One class throughout.** The same rule applies when the run is bound, to each tool result and member credit, at dispatch, and again on a follow-up read (the A5 lookup).
- **Minimised to the case.** The licence class isn't minimisation. The model sees only the one pinned case's facts that the evidence mapping names, inside a fixed schema. Other source columns (service area, purpose, expense type) never leave.
- **Unchanged:** the deployment, embeddings on regional Standard, Prompt Shields and personal-data detection on F0, untrusted-text wrapping, the spend ledger and human decisions. No residency or data-use approval step is added.

## Consequences

- Published council cases can be investigated once their months are ingested. Synthetic results don't show that a published case works: that needs a live run on one.
- Published files can name sole traders. The project decides nothing about any person and contacts no one ([DPIA](../dpia.md)).
- A new real source becomes eligible only when its licence is recorded and its adapter writes that licence and evidence page to the manifest.
- Rejected: keeping the model on generated data only, and a regional deployment of an older model.
