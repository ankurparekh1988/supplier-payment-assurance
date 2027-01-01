// Display helpers. Money stays a string end to end: grouping is text manipulation only,
// so no value is ever rounded through a JavaScript number.
import type { Provenance, SourceRef } from './api/contracts'

const MONEY = /^(-?)(\d+)\.(\d{2})$/

/** Format an exact API money string ("1250.00", "-0.01") as pounds. */
export function formatMoney(value: string): string {
  const match = MONEY.exec(value)
  if (match === null) throw new Error('not an exact money string')
  const [, sign, pounds, pence] = match
  return `${sign}£${pounds.replace(/\B(?=(\d{3})+(?!\d))/g, ',')}.${pence}`
}

/** Format an ISO date or timestamp as dd/mm/yyyy, from its date part (no time-zone shift). */
export function formatDate(iso: string): string {
  const [year, month, day] = iso.slice(0, 10).split('-')
  return `${day}/${month}/${year}`
}

// Every organisation here is a UK body, so a recorded moment reads the same for everyone:
// London time, with GMT or BST named so it is never ambiguous.
const UK_TIME = new Intl.DateTimeFormat('en-GB', {
  timeZone: 'Europe/London', day: '2-digit', month: '2-digit', year: 'numeric',
  hour: '2-digit', minute: '2-digit', second: '2-digit', hourCycle: 'h23', timeZoneName: 'short',
})

/** A stored moment (ISO 8601, any offset) as UK date and time, e.g. "16/12/2026 14:05:09 GMT". */
export function formatMoment(iso: string): string {
  const part = Object.fromEntries(UK_TIME.formatToParts(new Date(iso)).map((p) => [p.type, p.value]))
  // en-GB names British Summer Time "BST" and winter "GMT"; some engines say "UTC" in winter.
  const zone = part.timeZoneName === 'UTC' || part.timeZoneName === 'GMT+0' ? 'GMT' : part.timeZoneName
  return `${part.day}/${part.month}/${part.year} ${part.hour}:${part.minute}:${part.second} ${zone}`
}

const MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec']

/** Format an ISO date as its month ("Sep 2026"): fixed English names, no time-zone shift. */
export function formatMonth(iso: string): string {
  const [year, month] = iso.slice(0, 7).split('-')
  return `${MONTHS[Number(month) - 1]} ${year}`
}

/** The first 8 characters of an ID, for display beside the full value's accessible name. */
export const shortId = (id: string): string => id.slice(0, 8)

const LABELS = {
  status: {
    REVIEW_REQUIRED: 'To review',
    INCOMPLETE: 'Incomplete',
    SUPERSEDED: 'Superseded',
    CONFIRMED_BY_HUMAN: 'Confirmed',
    DISMISSED_BY_HUMAN: 'Dismissed',
  },
  family: { SAME_SUPPLIER: 'Same supplier', NEAR_ALIAS: 'Near alias' },
  severity: { HIGH: 'High', MEDIUM: 'Medium', LOW: 'Low' },
  decision: {
    NOT_DUPLICATE: 'Not a duplicate',
    CREDIT_CLEARED: 'Credit cleared',
    DUPLICATE_RECOVERY_REQUESTED: 'Duplicate: request recovery',
    BUDGET_HOLDER_QUERY: 'Query with budget holder',
  },
  role: {
    // Each role is named by the function it serves (AMD-06); auditors are internal or external.
    ap_clerk: 'Finance: AP clerk',
    ap_approver: 'Finance: AP approver',
    assurance_analyst: 'Payment assurance analyst',
    compliance_reviewer: 'Compliance reviewer',
    auditor: 'Auditor',
    admin: 'IT administrator',
  },
  state: { CURRENT: 'Current', REBUILDING: 'Rebuilding', STALE: 'Stale', NONE: 'None' },
  assessment: {
    possible_duplicate: 'Possible duplicate',
    likely_legitimate: 'Likely legitimate',
    undetermined: 'Undetermined',
  },
  stance: { supports: 'Supports a duplicate', challenges: 'Challenges a duplicate', context: 'Context' },
  coverage: { COMPLETE: 'complete', PARTIAL: 'partial', NO_TARGETS: 'no months to cover' },
  screeningStatus: { OPEN: 'Open', CONFIRMED: 'Confirmed match', FALSE_POSITIVE: 'False positive' },
  screeningDecision: { CONFIRMED: 'Confirmed match', FALSE_POSITIVE: 'False positive' },
  hitResult: { STRONG: 'Strong match', POSSIBLE: 'Possible match' },
  screenResult: { STRONG: 'Strong match', POSSIBLE: 'Possible match', NOT_SCREENED: 'Not screened: not cleared', NO_MATCH: 'No match' },
  subject: { SUPPLIER: 'Supplier', OFFICER: 'Officer', PSC: 'Person with significant control' },
  entryKind: { INDIVIDUAL: 'Individual', ENTITY: 'Entity', SHIP: 'Ship' },
  agreed: { COMPANY_NUMBER: 'Company number', POSTCODE: 'Postcode', BIRTH_MONTH: 'Birth month', NATIONALITY: 'Nationality' },
  check: { DIRECT: 'Supplier name', IDENTITY: 'Company identity', RELATED: 'Officers and PSCs' },
  checkState: { COMPLETE: 'Complete', NOT_SCREENED: 'Not screened', NOT_APPLICABLE: 'Not applicable' },
  checkReason: {
    NO_KEY: 'no Companies House key configured',
    COMPANY_UNVERIFIED: 'company not verified',
    COMPANY_AMBIGUOUS: 'company match ambiguous',
    CH_UNAVAILABLE: 'Companies House unavailable',
    CH_RATE_LIMITED: 'Companies House rate limit reached',
    CH_INCOMPLETE: 'Companies House record incomplete',
    NO_ACTIVE_LIST: 'no active sanctions list',
    LIST_INVALID: 'the latest sanctions list failed validation',
    RELATED_NOT_RUN: 'not run against the current list or company yet',
    DIRECT_NOT_RUN: 'not run against the current list yet',
  },
} satisfies Record<string, Record<string, string>>

export type LabelKind = keyof typeof LABELS

/** A fixed human label; an unknown value is shown as it is, never hidden. */
export function label(kind: LabelKind, value: string): string {
  return (LABELS[kind] as Record<string, string>)[value] ?? value
}

/** The signed-in organisation: the server's name for the tenant, or a neutral label. */
export const organisationName = (name: string | null): string => (name?.trim() ? name.trim() : 'Your organisation')

/** Where a case's or payment's records came from, as the server classified them. */
export function provenanceText(provenance: Provenance, sources: readonly SourceRef[]): string {
  const names = sources.map((s) => s.name).join(', ')
  switch (provenance) {
    case 'PUBLISHED':
      return `${names} · Published expenditure`
    case 'SYNTHETIC':
      // The records copy a publisher's file layout; the publisher published none of them.
      return `${names} expenditure format · Synthetic data`
    case 'MIXED':
      return 'Contains published and synthetic records'
    default:
      return 'Source provenance unavailable'
  }
}

/** What a potential exposure is not, given where its evidence came from. */
export function exposureNote(provenance: Provenance | null): string {
  if (provenance === 'PUBLISHED') return 'Not confirmed loss.'
  if (provenance === 'SYNTHETIC') return 'Synthetic records: not an actual council loss.'
  if (provenance === 'MIXED') return 'Includes synthetic records: not an actual council loss.'
  return 'Provenance unavailable: not a confirmed loss.'
}
