# Local evidence: one real Leeds month through detection, company identity and screening

One real month of Leeds City Council spending (September 2026, 19,043 payments) was run
through duplicate detection, the case build, Companies House company resolution and
sanctions screening on 2026-12-31. It ran in a disposable local database with its own
compose project and volume, copied from an earlier throwaway database that already held
the month. The app image was built from revision `5d4429c`. The Companies House calls
were made locally with the owner's own key against published data.

**Aggregates only:** no supplier, company, officer, PSC or list-entry name or number
appears here.

Sources:

- "Council spending", (c) Leeds City Council, 2026,
  <https://datamillnorth.org/dataset/council-spending-2gpp0>, file SHA-256
  `1ceadb8d88d312bc29064ecbde852e3656ea975154ba5f9035a5add1a608adc2`, the same bytes as
  the [ingestion evidence](ingest-leeds-2026-09.md).
- The UK Sanctions List, Foreign, Commonwealth & Development Office, dated 2026-12-30:
  6,478 active entries, XML SHA-256
  `502e62b7ad95e577564d1a04bca27ebe5b2c220f303bb793c3fde6b997bc83f6`, validated against
  the published schema (SHA-256
  `073d5db327d7a43c077b1a364118dacf8b7f45a6df91559a6001e34a83c8108a`).
- The Companies House public data API: search, company profile, officers and PSCs.

All three are licensed under the Open Government Licence v3.0.

## Coverage: one month only

Only September is imported locally. Detection reads 2026-05 to 2027-01 for Leeds, and
found every month except September absent. So every flag sits at a gap boundary and
every case is incomplete. That is what one month must produce, not a finding about Leeds.
August is not included because it would have to be fetched again.

## Duplicate detection and cases

| Measure | Value |
| --- | --- |
| Payments read | 19,043, of which 251 credits |
| Read scope | 2026-09 resolved; 2026-05 to 2026-08 and 2026-10 to 2027-01 absent |
| Flags | 801: same supplier 709 low and 91 medium; near alias 1 medium; none high |
| Flags at a gap boundary | 801 of 801 |
| Reversal pairing | 37 contested, 48 incomplete, none matched |
| Cases | 343, all incomplete; 286 low, 57 medium |
| Incomplete reasons | every case: credit unresolved and at the scope edge |
| Build aggregate | £3,479,227.46 over 342 payment components, each payment counted once |

The aggregate is the sum of `(n - 1 - m) x amount` before any credit is resolved and
without the neighbouring months. Resolving credits can only lower it; importing the
months either side can move it either way. It is not a loss estimate.

## Company identity

Of 4,248 suppliers, 3,396 have no company legal form and need no company identity. The
other 852 were each searched once.

| Search outcome | Complete | Stopped at five pages |
| --- | --- | --- |
| Several candidates | 76 | 718 |
| One candidate | 32 | 21 |
| No candidate | 1 | 4 |

| Final identity | Suppliers |
| --- | --- |
| Linked automatically: one exact, active, current name, confirmed by a profile read | 740 |
| Several candidates and no automatic link: a person decides | 97 |
| Search stopped at its page limit with no automatic link | 10 |
| Searched, no exact active name | 5 |

740 profiles were read, one per link. 642 of the 740 links came from a search that
stopped at its page limit. Under the previous rule none of those would have linked, and
each would have waited for a person. The stop is still recorded with every link.

Officers and PSCs were read for every linked company: 735 completely. Five stopped at a
limit, so those suppliers are not screened.

## Screening

| Result | All suppliers | No company form | Company form |
| --- | --- | --- | --- |
| No match | 3,953 | 3,381 | 572 |
| Possible | 178 | 15 | 163 |
| Strong | 0 | 0 | 0 |
| Not screened | 117 | 0 | 117 |

Every supplier without a company form was screened by name; none waited on Companies
House. The 117 not screened are the 112 without a company link and the 5 linked
companies whose officer or PSC read was incomplete.

| Possible hits by subject | Hits | Suppliers |
| --- | --- | --- |
| Supplier name | 80 | 50 |
| Officer | 36 | 15 |
| PSC | 229 | 127 |

Each of the 345 hits opened its own case, and all 345 are open for compliance review. A
possible hit is a name similarity, not a finding: nothing here was decided, and no
threshold was tuned on this data. The screening run took 20 minutes, mostly officer and
PSC reads under the request limit.

No request was throttled, refused or retried, and no check failed.

## Not kept

The per-supplier search, screening and pending outputs stay in a git-ignored local
directory because they name suppliers.
