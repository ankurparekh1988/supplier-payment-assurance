# Data sources and licences

No source data is stored in this repository. Each source keeps its own licence. Coverage
statements below are each publisher's **own words**; they are not generalized across
sources. Only a source whose licence is recorded here can reach the model, one case at a
time ([ADR 0020](adr/0020-model-input-synthetic-or-open-licensed-published-data.md)).

Contains public sector information licensed under the Open Government Licence v3.0.

| Source | Publisher | Licence and attribution | Status in this project |
| --- | --- | --- | --- |
| [Council spending (Leeds)](https://datamillnorth.org/dataset/council-spending-2gpp0) | Leeds City Council, via Data Mill North | Open Government Licence v3.0. Attribution: "Council spending, (c) Leeds City Council, [year], [link]. This information is licensed under the terms of the Open Government Licence." | **Ingested and normalized** locally by an operator-triggered job ([evidence](evidence/normalize-leeds-2026-09.md)) |
| [Camden Council Spend Over 500 GBP](https://opendata.camden.gov.uk/d/3ixw-qvb8) | London Borough of Camden | UK Open Government Licence v3.0; attribution "London Borough Of Camden" | Format verified; ingestion planned |
| [Invoices over £250 (Kent)](https://www.kent.gov.uk/about-the-council/finance-and-budget/spending/invoices-over-250) | Kent County Council | Open Government Licence: the publication page states none, but the council's [Data about the council](https://www.kent.gov.uk/about-the-council/information-and-data/data-about-the-council) page lets anyone reuse its published datasets under the OGL without asking permission | Format verified: one CSV a month (about 5–9 MB), alongside an XLSM; the adapter will read the official CSV only |
| [UK Sanctions List](https://www.gov.uk/government/publications/the-uk-sanctions-list) | Foreign, Commonwealth & Development Office | Recorded with the screening work item | Format verified (XML, XSD 4.33.3); ingestion planned |
| [Companies House Public Data API](https://developer.company-information.service.gov.uk/) | Companies House | Recorded with the Companies House work item | Access verified; integration planned |
| Camden Financial Standing Orders (Constitution Part 47) and Contract Standing Orders (Part 48), versions of 23 November 2026 | London Borough of Camden | Open Government Licence v3.0. Attribution: "Contains public sector information licensed under the Open Government Licence v3.0. Source: London Borough of Camden." No endorsement by the Council is implied | **Extracted** into 119 clauses and checked against the PDFs (see [procedure rules](#procedure-rules)) |
| [FATURA invoice dataset](https://zenodo.org/records/10371464) | Zenodo record 10371464 | CC BY 4.0 (the dataset; the accompanying paper has its own licence) | Benchmark split frozen; extraction planned |

## What each council says its data covers

**Leeds** (dataset notes): "we will now be publishing ALL transactions (note; areas may be
redacted as they may be commercially sensitive or there may be data protection issues)".

**Camden** (dataset description): "all the London Borough of Camden's financial
transactions over £500".

**Kent** (publication page): invoices and credit notes paid in the month with a net value
over £250, excluding VAT. "The invoice data does not include any personal information
that identifies an individual, or data that could compromise the protection or welfare
of an individual. Therefore payments relating to children or vulnerable adults for
example foster carers, home carers, and benefit payments are not published." Also: "The
reports are extracted by the payment date of the invoice so will show the original
payment and do not reflect any subsequent corrections."

| Council | Publisher's statement |
| --- | --- |
| Leeds | All transactions; some details redacted for commercial or data-protection reasons |
| Camden | Transactions over £500 |
| Kent | Invoices and credits over £250 net of VAT; excludes payments relating to children and vulnerable adults; original payments without later corrections |

So the common £500 view isn't complete or like-for-like across councils.

## What ingestion keeps

Each monthly file is imported on an operator's command, one month at a time, as one
all-or-nothing unit. For each distinct version of a file the service records a manifest:
the resource URL and name, when it was fetched, the HTTP validators, the SHA-256 and
size, the encoding, the header fingerprint, the adapter version, the licence evidence
and attribution, and the publisher's statement above in its own words.

- **Records are kept exactly as published,** in a private staging table: credits,
  amounts below £500, blank and redacted names, duplicate-looking rows and rows of the
  wrong width alike. Nothing is converted, trimmed or filtered at this stage.
- **Staged records can be read for exactly 168 hours** after staging, whether or not
  they have been normalized; from then on the only read path refuses. They are then
  deleted on the next retention run, in bounded batches, and any still held past the
  deadline are reported as overdue; the manifest stays. Deletion is live deletion:
  backups follow their own, shorter horizon, and no physical erasure is claimed.
- **A URL and a hash don't guarantee the file can be downloaded again.** Once staging is
  deleted, the exact bytes can be re-checked against the recorded hash only if the
  publisher still serves them. An expired version isn't staged again automatically.
- **The same bytes are one version;** changed bytes at the same address are a new
  version, and an old version is never overwritten.
- Supplier names are kept as the publisher shows them. They may include sole traders,
  whose personal data falls outside the open licence; the service doesn't enrich them or
  join them to other data to identify anyone.
- **Leeds card spend** (`Procurement Card` = Yes) is in the same file and is kept as
  published.

## How a Leeds record becomes a payment

Each staged version is normalized once, straight after staging. Every record becomes
either a payment or a rejection with a code; nothing is dropped, and the counts are
reconciled to the records staged.

| Leeds column | Payment field | Rule |
| --- | --- | --- |
| `Beneficiary Name` | supplier name and status | Trimmed only. Blank → `BLANK`; an exact publisher redaction marker → `REDACTED`; otherwise kept as published (`NAMED`). Blank and redacted payments are still payments, never suppliers |
| `Amount` | amount | A plain decimal (`-12.50`, `5258.90`; more decimal places are allowed), held exactly and rounded half-to-even to the penny. Negative amounts are credits and are kept |
| `Payment Date` | payment date | Exactly `DD/MM/YYYY` and a real date. It may fall outside the file's month; it is kept as published |
| `Category Internal Name` | expense type | Trimmed; kept as published (including a trailing `?` Leeds shows on some values) |
| `Transaction Number` | reference | Trimmed. Not assumed unique: repeated numbers are separate payments |
| `Irrecoverable VAT Amount` | VAT, if any | The same amount rule; blank means none. No VAT or gross/net arithmetic is done: Leeds doesn't state its amount basis, so amounts are recorded "as published" |
| `Procurement Card` | card payment | `Yes` or `No` |
| `Service Division Label`, `Purpose` | service area, purpose | Trimmed; kept for case context only, not logged or exported |

`Organisation Code`, `Organisation Label`, `Effective Date`, `Organisational Unit`,
`Detailed Expenditure Code` and `Capital Or Revenue` aren't carried forward; they leave
with the staged records.

A record is rejected, with the first failure as its code, if it has the wrong number of
fields, is entirely empty, or has a missing or malformed amount or date, an amount of a
trillion pounds or more, a card flag other than `Yes`/`No`, or a text field over 500
characters. A rejection keeps its record and line number and a fingerprint of where it
came from, never its content.

A beneficiary that looks like a redaction but isn't one of the reviewed markers stops
the whole version for review, rather than being guessed either way.

**The common £500 view** holds current payments of £500 or more either way (a large
credit counts). It isn't complete or like-for-like across councils: Leeds publishes all
transactions, Camden only those over £500, and Kent invoices and credits over £250 net of
VAT, where Leeds and Camden amounts include irrecoverable VAT.

## Consequences for the analysis

- Payment types a publisher excludes are out of scope; the service can't detect anything
  in them.
- Redacted supplier names are never treated as a supplier.
- A supplier is a grouping of published name spellings within one tenant, not a verified
  legal entity: two organisations with the same name share a supplier, and one
  organisation published under two genuinely different names stays two.
- Where a publisher shows original payments without later corrections, a corrected
  payment can resemble a duplicate. Such flags are labelled accordingly and stay review
  candidates; nothing is decided automatically.

## Procedure rules

Rulebooks are stored as corpus files under `src/spa/corpora/rules/`, one per version, and
loaded into shared, insert-only tables ([ADR 0005](adr/0005-postgresql-hybrid-retrieval.md)).

- **Camden (published).** Both Camden documents were extracted from the council's PDFs with
  `scripts/extract_camden_rules.py` (pypdf, a pinned dev-only dependency). Each clause's
  words were checked in order against the PDF text; three table clauses are checked as a
  set of words instead, as the file notes. Footnotes are left out and their markers kept
  as printed. Each file records the PDF's SHA-256, page count and the version's effective
  date. The text is reused under the Open Government Licence v3.0 with the attribution
  above and shown with it, and it's never presented as the council's endorsement. Only the
  versions of 23 November 2026 are held, so no Camden rule is in force for a payment
  before that date.
- **Brackenford (synthetic).** A fictional rulebook in two versions (April 2025 and
  October 2026), written for testing. It applies only to synthetic payments and is always
  shown as "Synthetic rule for testing. Not any council's policy."
- **Not held.** No Leeds or Kent rulebook is stored. A published payment from a council
  without a cleared rulebook gets no rule: the draft states that no authorised procedure
  rule applies.

## Synthetic months (hosted runs)

Azure holds synthetic data only. `python -m spa.jobs ingest synthetic` generates a month in the pinned Leeds layout, deterministically from the period (`spa/adapters/councils/synthetic.py`): every name and organisation field is synthetic, and the manifest records adapter `leeds-synthetic/1`, licence `synthetic` and a `synthetic://` URL. Normalization, resolution and detection run unchanged.

Exactly these rows share a supplier and an amount (at least £500.00, within 14 days): `--pairs` pairs within the month (the 10th and 13th), and `--boundary` rows on the 28th that pair with the next month's 3rd. Every other row's amount is unique, so detection should flag exactly the planted pairs.

