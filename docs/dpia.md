# Data protection impact assessment

Following the ICO's approach. Not legal advice. This page starts with the processing
location of model inference; the full assessment (data inventory, retention, erasure) is
planned with the document lifecycle work.

## Model inference outside the UK

| | |
| --- | --- |
| **Processing** | The investigation agent and its planned evaluation judge send prompts to a chat model and read its responses. |
| **Status** | The agent is built and tested offline with a scripted model. The Azure deployments exist; no published case has been sent to the model. |
| **Where** | GPT-5.4 mini on Azure Global Standard, in a UK South resource. Prompts and responses may be processed in any Azure geography where the model is deployed; Microsoft keeps covered data at rest in the resource's designated geography, the UK, and doesn't use prompts or outputs to train its models. Embeddings use regional Standard in UK South, processed within the UK geography (Microsoft may process across regions in that geography). The safety services (Prompt Shields, personal-data detection) are F0 resources in UK South. |
| **What may be sent** | One case at a time, wholly synthetic or wholly historical council data published under the Open Government Licence v3.0 with its licence recorded ([data sources](data-sources.md)), under a fixed question. Mixed or unknown cases, free text, private, live or unpublished data, data without a recorded licence and special category data are refused. |
| **Source, licence and lawful basis** | Councils publish these payment files for transparency and reuse under OGL v3.0. Reusing them to look for duplicate payments is a legitimate interest; the processing needs no new data and makes no decision about any person. |
| **Minimisation** | Only the one case under investigation, and only the facts the evidence mapping names (amounts, payment dates, source period and record number, roles, reversal status and flags), inside a fixed schema. A published supplier name never leaves: the model sees only a reference, the same for the same name within a run. Other source columns, such as service area and purpose, never leave. |
| **How that is enforced** | A check before the affected reservation or send, applied when the run is bound, to each tool result and linked credit, at dispatch and before any follow-up request, over the whole request, in local runs too, tested offline. A request that would carry published text is refused. Synthetic text still passes Prompt Shields, personal-data redaction and untrusted-text wrapping; the spend ledger and human decisions apply to every run. |
| **Personal data** | Published files can include sole traders' names, whose personal data falls outside the open licence. Those names, and anything else a published name field holds, are never sent: the model sees only which payments share a name. The project contacts no one, doesn't enrich or join names to other data, and handles no special category data (such as health data). |
| **Why Global Standard** | GPT-5.4 mini is the current model with the tool support the agent needs (scheduled to retire on 21 September 2027). The regionally processed models in UK South are older and retire sooner, and there is no UK data zone. UK GDPR doesn't require UK-only processing, and this project has no residency requirement. |
| **For a real deployment** | An organization would decide with its privacy and security owners: data classification, contractual commitments, processor and transfer arrangements, and controls. A region name alone doesn't settle whether a transfer is restricted. |

See [ADR 0020](adr/0020-model-input-synthetic-or-open-licensed-published-data.md) and
[where model inference runs](architecture.md#where-model-inference-runs-deployed-not-yet-called).
