# Data protection impact assessment

Following the ICO's approach. Not legal advice. This page starts with the processing
location of model inference; the full assessment (data inventory, retention, erasure) is
planned with the document lifecycle work.

## Model inference outside the UK

| | |
| --- | --- |
| **Processing** | The investigation agent and its planned evaluation judge send prompts to a chat model and read its responses. |
| **Status** | The agent is built and tested offline with a scripted model. The Azure deployments exist, but the app still runs with fake AI services and no model has been called. |
| **Where** | GPT-5.4 mini on Azure Global Standard, in a UK South resource. Prompts and responses may be processed in any Azure geography where the model is deployed; Microsoft keeps covered data at rest in the resource's designated geography, the UK. Embeddings use regional Standard in UK South, processed within the UK geography (Microsoft may process across regions in that geography). The safety services (Prompt Shields, personal-data detection) are F0 resources in UK South. |
| **What may be sent** | Generated payment records in the Leeds format and fixed demo questions only: the question, every tool result and every follow-up turn. Real council records, real screening results, private invoices and free text are out. |
| **How that is enforced** | Built and tested offline: a check before anything is reserved or sent that refuses real, mixed or unverified content, in local runs too, tested with fakes. No chat request is allowed yet. The existing controls also apply: Prompt Shields, personal-data redaction, untrusted-text wrapping, the spend ledger and human decisions. |
| **Personal data** | None intended. Generated records name generated suppliers. A defect in the check could send real data, so the check refuses by default and is tested before any call. |
| **Why not UK-only** | The regionally processed pay-per-token models in UK South retire on 14 April 2027, and the subscription's eligibility to deploy the deprecated GPT-4.1 mini is unconfirmed. For GPT-5.4 mini, Global Standard is its only synchronous pay-per-token deployment type in UK South; the batch and provisioned-throughput types don't fit an interactive agent on a pay-per-use budget. |
| **Real council data** | Stays out of this inference path. Using real-derived evidence later needs its own decision: a reviewed, minimized form with its linkage risk assessed, or a regional model. |
| **For a real deployment** | An organization would decide with its privacy and security owners: data classification, contractual commitments, processor and transfer arrangements, and controls. A region name alone doesn't settle whether a transfer is restricted. |

See [ADR 0016](adr/0016-global-standard-for-generated-demo-data-only.md) and
[where model inference runs](architecture.md#where-model-inference-runs-deployed-not-yet-called).
