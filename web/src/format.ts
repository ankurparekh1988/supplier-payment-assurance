// Display helpers. Money stays a string end to end: grouping is text manipulation only,
// so no value is ever rounded through a JavaScript number.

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
    ap_clerk: 'AP clerk',
    ap_approver: 'AP approver',
    assurance_analyst: 'Assurance analyst',
    compliance_reviewer: 'Compliance reviewer',
    auditor: 'Auditor',
    admin: 'Administrator',
  },
  state: { CURRENT: 'Current', REBUILDING: 'Rebuilding', STALE: 'Stale', NONE: 'None' },
  coverage: { COMPLETE: 'complete', PARTIAL: 'partial', NO_TARGETS: 'no months to cover' },
} satisfies Record<string, Record<string, string>>

export type LabelKind = keyof typeof LABELS

/** A fixed human label; an unknown value is shown as it is, never hidden. */
export function label(kind: LabelKind, value: string): string {
  return (LABELS[kind] as Record<string, string>)[value] ?? value
}
