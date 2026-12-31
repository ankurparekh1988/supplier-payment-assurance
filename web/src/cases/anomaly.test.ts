import { expect, test } from 'vitest'
import type { PostDissolution, RuleOutcome, TenantSummary } from '../api/contracts'
import { exposureText, GAPS, gapLabel, gapRows, ruleRows, summaryFigures } from './anomaly'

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

test('the exposure says when there is no measure and when a credit is unresolved', () => {
  expect(exposureText({ exposure: null, credit_unresolved: false })).toBe('No exposure measure')
  expect(exposureText({ exposure: '0.00', credit_unresolved: false })).toBe('£0.00')
  expect(exposureText({ exposure: '2000.00', credit_unresolved: true })).toBe('£2,000.00 · Credit unresolved')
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
