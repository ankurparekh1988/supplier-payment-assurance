import { expect, test } from 'vitest'
import type { AnomalyCase, AnomalyDetail, Me, PostDissolution, RuleOutcome, TenantSummary } from '../api/contracts'
import {
  anomalyNotDecidable,
  cardLabel,
  exposureText,
  GAPS,
  gapLabel,
  gapRows,
  historyRows,
  kindsText,
  notEvaluatedNote,
  ruleRows,
  summaryFigures,
} from './anomaly'

const rule = (over: Partial<RuleOutcome>): RuleOutcome => ({ kind: 'UNUSUAL_AMOUNT', verdict: 'CLEAR', gap: null, evidence: {}, ...over })

test('every gap reason has its own words, and none says clear', () => {
  for (const gap of GAPS) {
    expect(gapLabel(gap)).not.toBe(gap)
    expect(gapLabel(gap).toLowerCase()).not.toContain('clear')
  }
  expect(new Set(GAPS.map(gapLabel)).size).toBe(GAPS.length)
})

test('a gap reads as not evaluated with its reason, never as clear', () => {
  const rows = ruleRows([
    rule({ verdict: 'GAP', gap: 'HISTORY_GAP' }),
    rule({ kind: 'OFF_CYCLE', verdict: 'CLEAR' }),
    rule({ kind: 'POST_DISSOLUTION', verdict: 'NOT_APPLICABLE' }),
    rule({ kind: 'UNMATCHED_CREDIT', verdict: 'FLAGGED', evidence: { candidates: '0' } }),
  ])
  expect(rows.map((r) => [r.rule, r.result])).toEqual([
    ['Unmatched credit', 'Flagged'],
    ['Paid after dissolution', 'Not applicable'],
    ['Unusual amount', `Not evaluated: ${gapLabel('HISTORY_GAP')}`],
    ['Off-cycle payment', 'Clear'],
  ])
  expect(rows[2].result).not.toMatch(/clear/i)
  expect(rows[0].evidence).toEqual([['Credit candidates', '0']])
})

const open = 'REVIEW_REQUIRED' as const
test('the exposure says when there is no measure and when a credit is unresolved', () => {
  expect(exposureText({ status: open, exposure: null, credit_unresolved: false })).toBe('No exposure measure')
  expect(exposureText({ status: open, exposure: '0.00', credit_unresolved: false })).toBe('£0.00')
  expect(exposureText({ status: open, exposure: '2000.00', credit_unresolved: true })).toBe('£2,000.00 · Credit unresolved')
})

test('a superseded case shows no current exposure, says its flag no longer applies, and is not called decided', () => {
  const c = { status: 'SUPERSEDED' as const, exposure: null, credit_unresolved: false, kinds: ['POST_DISSOLUTION' as const] }
  expect(exposureText(c)).toBe('None: no longer flagged')
  expect(kindsText(c)).toBe('No longer flagged (was: Paid after dissolution)')
  expect(kindsText({ ...c, status: open })).toBe('Paid after dissolution')
  const me = { permissions: ['case.decide'] } as unknown as Me
  const detail = (status: AnomalyCase['status']) => ({ case: { status, evidence_current: true } }) as unknown as AnomalyDetail
  expect(anomalyNotDecidable(me, detail('SUPERSEDED'))).toBe('No rule flags this payment on current evidence, so there is nothing to decide. A new flag reopens it.')
  expect(anomalyNotDecidable(me, detail('SUPERSEDED'))).not.toMatch(/decided/)
  expect(anomalyNotDecidable(me, detail('DISMISSED_BY_HUMAN'))).toBe('This case is decided. Changed evidence reopens it.')
})

test('with no gaps the queue claims nothing about evaluation', () => {
  expect(notEvaluatedNote([])).toBe('No gaps recorded in available runs.')
  expect(notEvaluatedNote(gapRows({ 'OFF_CYCLE.HISTORY_GAP': 2 }))).toBe(
    'Payments a rule could not check, from each month’s latest run. They are not clear results.',
  )
})

test('the history shows each earlier payment once, dated, exact, with the card label', () => {
  const rows = historyRows([
    { payment_id: 'a', payment_date: '2026-06-17', amount: '100.00', card_payment: false },
    { payment_id: 'b', payment_date: '2026-06-29', amount: '100.00', card_payment: true },
    { payment_id: 'c', payment_date: '2026-07-13', amount: '100.00', card_payment: null },
  ])
  expect(rows).toEqual([
    { id: 'a', date: '17/06/2026', amount: '£100.00', card: 'No' },
    { id: 'b', date: '29/06/2026', amount: '£100.00', card: 'Procurement card' },
    { id: 'c', date: '13/07/2026', amount: '£100.00', card: 'Not published' },
  ])
  expect(cardLabel(true)).toBe('Procurement card')
})

test('the history payment ids never show as rule evidence', () => {
  const [row] = ruleRows([rule({ evidence: { history: '6', payments: 'a,b' } })])
  expect(row.evidence).toEqual([['Earlier payments', '6']])
})

test('the queue gap counts are labelled by rule and reason, largest first', () => {
  expect(gapRows({ 'OFF_CYCLE.HISTORY_GAP': 2, 'POST_DISSOLUTION.COMPANY_NOT_LINKED': 5 })).toEqual([
    { rule: 'Paid after dissolution', reason: gapLabel('COMPANY_NOT_LINKED'), count: 5 },
    { rule: 'Off-cycle payment', reason: gapLabel('HISTORY_GAP'), count: 2 },
  ])
})

const pd = (over: Partial<PostDissolution> = {}): PostDissolution => ({
  gross_value: '6000.00', payments: 1, credit_unresolved: 0, current: true, label: 'Gross, after dissolution.', ...over,
})
const summary = (post: PostDissolution): TenantSummary =>
  ({ potential_exposure: '150.00', label: 'Duplicate label.', post_dissolution: post }) as TenantSummary

test('the summary has two labelled figures, a note that they may overlap, and no total', () => {
  const { figures, note } = summaryFigures(summary(pd()))
  expect(figures.map((f) => [f.title, f.value])).toEqual([
    ['Potential duplicate exposure', '£150.00'],
    ['Paid after dissolution (gross)', '£6,000.00'],
  ])
  expect(figures.map((f) => f.caption)).toEqual(['Duplicate label.', '1 payment · 0 with an unresolved credit. Gross, after dissolution.'])
  expect(note).toBe('Separate measures: they may overlap; not added.')
  expect(JSON.stringify(figures)).not.toContain('6,150')
})

test('a figure that is not current shows a dash and says why', () => {
  const [, figure] = summaryFigures(summary(pd({ gross_value: null, payments: null, credit_unresolved: null, current: false }))).figures
  expect(figure.value).toBe('—')
  expect(figure.caption).toBe('Shown when every month has an anomaly run on current evidence. Gross, after dissolution.')
})

test('the evidence keys the rules record have labels', () => {
  const [row] = ruleRows([rule({ kind: 'OFF_CYCLE', evidence: { cycle_days: '28', days_since: '7', missing: '2026-11' } })])
  expect(row.evidence.map(([k]) => k)).toEqual(['Median interval (days)', 'Days since the last payment', 'Months not loaded'])
})
