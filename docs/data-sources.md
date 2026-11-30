# Data sources and licences

No source data is stored in this repository. Each source keeps its own licence. Coverage
statements below are each publisher's **own words**; they are not generalized across
sources.

| Source | Publisher | Licence and attribution | Status in this project |
| --- | --- | --- | --- |
| [Council spending (Leeds)](https://datamillnorth.org/dataset/council-spending-2gpp0) | Leeds City Council, via Data Mill North | Open Government Licence v3.0. Attribution: "Council spending, (c) Leeds City Council, [year], [link]. This information is licensed under the terms of the Open Government Licence." | Format verified; ingestion planned |
| [Camden Council Spend Over 500 GBP](https://opendata.camden.gov.uk/d/3ixw-qvb8) | London Borough of Camden | UK Open Government Licence v3.0; attribution "London Borough Of Camden" | Format verified; ingestion planned |
| [Invoices over £250 (Kent)](https://www.kent.gov.uk/about-the-council/finance-and-budget/spending/invoices-over-250) | Kent County Council | **No licence stated on the publication page; reuse terms requested from the council** | **Not used** until terms are confirmed |
| [UK Sanctions List](https://www.gov.uk/government/publications/the-uk-sanctions-list) | Foreign, Commonwealth & Development Office | Recorded with the screening work item | Format verified (XML, XSD 4.33.3); ingestion planned |
| [Companies House Public Data API](https://developer.company-information.service.gov.uk/) | Companies House | Recorded with the Companies House work item | Access verified; integration planned |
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

## Consequences for the analysis

- Payment types a publisher excludes are out of scope; the service can't detect anything
  in them.
- Redacted supplier names are never treated as a supplier.
- Where a publisher shows original payments without later corrections, a corrected
  payment can resemble a duplicate. Such flags are labelled accordingly and stay review
  candidates; nothing is decided automatically.
