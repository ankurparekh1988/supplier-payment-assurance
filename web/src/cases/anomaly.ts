// Words for anomaly cases: rule outcomes, gap reasons, exposure and the two summary figures.
// A gap is a rule that could not be evaluated; it never reads as clear.
import type { AnomalyCase, AnomalyDecisionCode, AnomalyDetail, Me, RuleOutcome, TenantSummary } from '../api/contracts'
import { formatMoney } from '../format'

export const KINDS = ['UNMATCHED_CREDIT', 'POST_DISSOLUTION', 'UNUSUAL_AMOUNT', 'OFF_CYCLE'] as const
const KIND: Record<string, string> = {
  UNMATCHED_CREDIT: 'Unmatched credit',
  POST_DISSOLUTION: 'Paid after dissolution',
  UNUSUAL_AMOUNT: 'Unusual amount',
  OFF_CYCLE: 'Off-cycle payment',
}
export const kindLabel = (kind: string): string => KIND[kind] ?? kind

export const GAPS = [
  'UNALIGNED',
  'HISTORY_GAP',
  'INSUFFICIENT_HISTORY',
  'COMPANY_NOT_LINKED',
  'COMPANY_EVIDENCE_UNRELIABLE',
  'COMPANY_STATUS_UNKNOWN',
  'COMPANY_DATES_UNKNOWN',
  'STATUS_AFTER_CHECK',
] as const
const GAP: Record<string, string> = {
  UNALIGNED: 'payment dated outside its month',
  HISTORY_GAP: 'months needed for the check are missing or not resolved',
  INSUFFICIENT_HISTORY: 'fewer than 4 earlier payments',
  COMPANY_NOT_LINKED: 'supplier not linked to a company',
  COMPANY_EVIDENCE_UNRELIABLE: 'company link or profile not reliable',
  COMPANY_STATUS_UNKNOWN: 'company status unknown',
  COMPANY_DATES_UNKNOWN: 'company dates missing or contradictory',
  STATUS_AFTER_CHECK: 'paid after the last company check',
}
/** Why a rule was not evaluated, in words; an unknown code is shown as it is. */
export const gapLabel = (gap: string): string => GAP[gap] ?? gap

const EVIDENCE: Record<string, string> = {
  as_of: 'As of month',
  history: 'Earlier payments',
  median: 'Median amount',
  cycle_days: 'Median interval (days)',
  days_since: 'Days since the last payment',
  missing: 'Months not loaded',
  candidates: 'Credit candidates',
  company: 'Company number',
  status: 'Company status',
  incorporated_on: 'Incorporated',
  dissolved_on: 'Dissolved',
  checked_at: 'Checked',
  method: 'Link method',
  check: 'Company check',
}

export type RuleRow = { kind: string; rule: string; result: string; evidence: [string, string][] }

/** One row per rule, flagged first, gaps before clear; a gap says "Not evaluated". */
export function ruleRows(rules: readonly RuleOutcome[]): RuleRow[] {
  const order = { FLAGGED: 0, NOT_APPLICABLE: 1, GAP: 2, CLEAR: 3 }
  return [...rules]
    .sort((a, b) => order[a.verdict] - order[b.verdict] || KINDS.indexOf(a.kind) - KINDS.indexOf(b.kind))
    .map((r) => ({
      kind: r.kind,
      rule: kindLabel(r.kind),
      result:
        r.verdict === 'GAP'
          ? `Not evaluated: ${gapLabel(r.gap ?? 'unknown')}`
          : { FLAGGED: 'Flagged', CLEAR: 'Clear', NOT_APPLICABLE: 'Not applicable' }[r.verdict],
      evidence: Object.entries(r.evidence).map(([k, v]) => [EVIDENCE[k] ?? k, v]),
    }))
}

/** A case's exposure: an amount, with any unresolved credit said, or no measure. */
export function exposureText(c: Pick<AnomalyCase, 'exposure' | 'credit_unresolved'>): string {
  if (c.exposure === null) return 'No exposure measure'
  return c.credit_unresolved ? `${formatMoney(c.exposure)} · Credit unresolved` : formatMoney(c.exposure)
}

export type GapRow = { rule: string; reason: string; count: number }

/** The queue's not-evaluated counts, by rule and reason, largest first. */
export function gapRows(gaps: Record<string, number>): GapRow[] {
  return Object.entries(gaps)
    .filter(([, n]) => n > 0)
    .map(([key, count]) => {
      const [kind, gap] = key.split('.')
      return { rule: kindLabel(kind), reason: gapLabel(gap ?? key), count }
    })
    .sort((a, b) => b.count - a.count || a.rule.localeCompare(b.rule))
}

export type Figure = { title: string; value: string; caption: string }

/** The two separate figures and the note that keeps them apart; there is no total. */
export function summaryFigures(s: Pick<TenantSummary, 'potential_exposure' | 'label' | 'post_dissolution'>): {
  figures: [Figure, Figure]
  note: string
} {
  const pd = s.post_dissolution
  const payments = pd.payments ?? 0
  return {
    figures: [
      { title: 'Potential duplicate exposure', value: s.potential_exposure !== null ? formatMoney(s.potential_exposure) : '—', caption: s.label },
      {
        title: 'Paid after dissolution (gross)',
        value: pd.current && pd.gross_value !== null ? formatMoney(pd.gross_value) : '—',
        caption: pd.current
          ? `${payments} ${payments === 1 ? 'payment' : 'payments'} · ${pd.credit_unresolved ?? 0} with an unresolved credit. ${pd.label}`
          : `Shown when every month has an anomaly run on current evidence. ${pd.label}`,
      },
    ],
    note: 'Separate measures: they may overlap; not added.',
  }
}

export const DECISIONS: readonly AnomalyDecisionCode[] = ['NO_ISSUE', 'CREDIT_CLEARED', 'RECOVERY_REQUESTED', 'BUDGET_HOLDER_QUERY']
const DECISION: Record<string, string> = {
  NO_ISSUE: 'No issue',
  CREDIT_CLEARED: 'Credit cleared',
  RECOVERY_REQUESTED: 'Recovery requested',
  BUDGET_HOLDER_QUERY: 'Budget holder query',
}
export const decisionLabel = (code: string): string => DECISION[code] ?? code

const STATUS: Record<string, string> = {
  REVIEW_REQUIRED: 'To review',
  CONFIRMED_BY_HUMAN: 'Recovery requested',
  DISMISSED_BY_HUMAN: 'Dismissed',
  SUPERSEDED: 'Superseded',
}
export const statusLabel = (status: string): string => STATUS[status] ?? status

/** Why this person can't decide this anomaly case now, or null when the form may show. */
export function anomalyNotDecidable(me: Me, detail: AnomalyDetail): string | null {
  if (!me.permissions.includes('case.decide')) return 'Your role can read this case but not record a decision.'
  if (detail.case.status !== 'REVIEW_REQUIRED') return 'This case is decided. Changed evidence reopens it.'
  if (!detail.case.evidence_current) return 'The evidence changed since this case was built. It can be decided after the anomaly rules run again.'
  return null
}
