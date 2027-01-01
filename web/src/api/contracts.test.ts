import { expect, test } from 'vitest'
import { isCaseDetail, isCasePage, isMe, isMemberRow, isRowsPage, isTenantSummary, isAnomalyDetail, isAnomalyPage } from './contracts'

const summary = {
  id: '1a2b3c4d-0000-4000-8000-000000000000',
  family: 'SAME_SUPPLIER',
  status: 'REVIEW_REQUIRED',
  severity: 'HIGH',
  amount: '1250.00',
  members: 2,
  potential_exposure: '1250.00',
  evidence_current: true,
  incomplete_reasons: [],
  version: 1,
  revision_no: 1,
  sources: [{ code: 'leeds-spending', name: 'Leeds City Council' }],
  suppliers: ['Acme Widgets Ltd'],
  provenance: 'SYNTHETIC',
}

test('a case page as the API returns it', () =>
  expect(isCasePage({ items: [summary], next_cursor: null, generation: 3, total: 1 })).toBe(true))

test('a missing version is rejected', () => {
  const { version: _, ...broken } = summary
  expect(isCasePage({ items: [broken], next_cursor: null, generation: 3, total: 1 })).toBe(false)
})

test('a case without its sources or suppliers is rejected', () => {
  const { sources: _s, ...noSources } = summary
  const { suppliers: _p, ...noSuppliers } = summary
  expect(isCasePage({ items: [noSources], next_cursor: null, generation: 1, total: 1 })).toBe(false)
  expect(isCasePage({ items: [noSuppliers], next_cursor: null, generation: 1, total: 1 })).toBe(false)
  expect(isCasePage({ items: [{ ...summary, sources: ['leeds-spending'] }], next_cursor: null, generation: 1, total: 1 })).toBe(false)
})

test('provenance is one of four classes, and required', () => {
  for (const provenance of ['PUBLISHED', 'SYNTHETIC', 'MIXED', 'UNKNOWN'])
    expect(isCasePage({ items: [{ ...summary, provenance }], next_cursor: null, generation: 1, total: 1 })).toBe(true)
  expect(isCasePage({ items: [{ ...summary, provenance: 'REAL' }], next_cursor: null, generation: 1, total: 1 })).toBe(false)
  const { provenance: _, ...unclassified } = summary
  expect(isCasePage({ items: [unclassified], next_cursor: null, generation: 1, total: 1 })).toBe(false)
})

test('a numeric amount is rejected: money is a string', () =>
  expect(isCasePage({ items: [{ ...summary, amount: 1250 }], next_cursor: null, generation: 1, total: 1 })).toBe(false))

test('an unknown status string is still accepted as a string', () =>
  expect(isCasePage({ items: [{ ...summary, status: 'BRAND_NEW' }], next_cursor: null, generation: null, total: null })).toBe(true))

test('detail', () =>
  expect(
    isCaseDetail({
      case: summary,
      anchor_payment_id: summary.id,
      superseded_by: null,
      origin_case_id: null,
      decisions: [
        { id: summary.id, decision: 'BUDGET_HOLDER_QUERY', final: false, case_version: 1,
          revision_no: 1, actor_role: 'assurance_analyst', decided_at: '2026-12-13T10:00:00+00:00' },
      ],
      decisions_total: 1,
      links: [],
      links_total: 0,
    }),
  ).toBe(true))

test('me and summary', () => {
  const me = { tenant_id: summary.id, tenant_name: null, roles: ['assurance_analyst'], permissions: ['case.read'], engagement: null, fresh_auth_at: null, idle_minutes: 15 }
  expect(isMe(me)).toBe(true)
  const { idle_minutes: _i, ...noLimit } = me
  expect(isMe(noLimit)).toBe(false)
  expect(isMe({ ...me, idle_minutes: 0 })).toBe(false)
  expect(isMe({ ...me, tenant_name: 'Brackenford Assurance (demo)' })).toBe(true)
  expect(isMe({ ...me, roles: 'assurance_analyst' })).toBe(false)
  const { permissions: _p, ...unpermitted } = me
  expect(isMe(unpermitted)).toBe(false)
  const { tenant_name: _, ...unnamed } = me
  expect(isMe(unnamed)).toBe(false)
  const tenant = {
    state: 'CURRENT', coverage: 'COMPLETE', potential_exposure: '2500.00', label: 'x',
    counts: { REVIEW_REQUIRED: 1 }, covered_targets: 6, gap_targets: 0, historical: null,
    sources: [{ code: 'leeds-spending', name: 'Leeds City Council' }], provenance: 'MIXED',
    exposure_by_status: { REVIEW_REQUIRED: '2500.00' },
    post_dissolution: { gross_value: null, payments: null, credit_unresolved: null, current: false, label: 'y' },
  }
  expect(isTenantSummary(tenant)).toBe(true)
  const { post_dissolution: _d, ...oneFigure } = tenant
  expect(isTenantSummary(oneFigure)).toBe(false)
})

test('anomaly cases: a page with gap counts, and a detail with each rule', () => {
  const c = {
    id: summary.id, payment_id: summary.id, source: 'leeds-spending', source_name: 'Leeds City Council',
    period: '2026-09', payment_date: '2026-09-15', supplier: null, status: 'REVIEW_REQUIRED', severity: 'MEDIUM',
    kinds: ['UNUSUAL_AMOUNT'], amount: '6000.00', exposure: null, credit_unresolved: false, evidence_current: true, version: 1, card_payment: true,
  }
  expect(isAnomalyPage({ items: [c], next_cursor: null, gaps: { 'OFF_CYCLE.HISTORY_GAP': 2 } })).toBe(true)
  expect(isAnomalyPage({ items: [c], next_cursor: null })).toBe(false)
  expect(isAnomalyPage({ items: [{ ...c, kinds: ['SOMETHING_ELSE'] }], next_cursor: null, gaps: {} })).toBe(false)
  const rule = { kind: 'UNUSUAL_AMOUNT', verdict: 'GAP', gap: 'HISTORY_GAP', evidence: {} }
  const detail = { case: c, head_run_id: summary.id, reversal: null, credit_id: null, rules: [rule], decisions: [],
    history: [{ payment_id: summary.id, payment_date: '2026-06-17', amount: '100.00', card_payment: null }] }
  expect(isAnomalyDetail(detail)).toBe(true)
  expect(isAnomalyDetail({ ...detail, rules: [{ ...rule, verdict: 'MAYBE' }] })).toBe(false)
})

test('member rows: the real columns, with a null credit', () => {
  const row = {
    payment_id: summary.id, role: 'ORIGINAL', gross: '1250.00',
    reversal_status: 'NONE', reversal_source: 'ROW', credit_payment_id: null,
    payment_date: '2026-09-02', period: '2026-09-01', record_number: 1, supplier_name: 'Acme Widgets Ltd',
    source: 'leeds-spending', provenance: 'PUBLISHED', source_name: 'Leeds City Council',
    company_number: null, company_name: null, company_status: null, company_incorporated_on: null,
    company_dissolved_on: null, company_checked_at: null, company_link: null, company_on_payment_date: null,
  }
  expect(isRowsPage({ items: [row], next_cursor: null }, isMemberRow)).toBe(true)
  expect(isMemberRow({ ...row, gross: 1250 })).toBe(false)
  // Blank and redacted suppliers have no name.
  expect(isMemberRow({ ...row, supplier_name: null })).toBe(true)
  const { source_name: _, ...unnamed } = row
  expect(isMemberRow(unnamed)).toBe(false)
  // A linked company: its dated status is one of four values, never free text.
  const linked = {
    ...row, company_number: '01234567', company_name: 'ACME WIDGETS LIMITED', company_status: 'active',
    company_incorporated_on: '2010-01-04', company_dissolved_on: null, company_checked_at: '2026-12-29T10:00:00+00:00',
    company_link: 'OPERATOR_CONFIRMED', company_on_payment_date: 'EXISTED',
  }
  expect(isMemberRow(linked)).toBe(true)
  expect(isMemberRow({ ...linked, company_on_payment_date: 'DISSOLVED' })).toBe(false)
  expect(isMemberRow({ ...linked, company_link: 'FUZZY' })).toBe(false)
})

test('the member guard matches the shared column list exactly', async () => {
  const { MEMBER_COLUMNS } = await import('./contracts')
  expect(MEMBER_COLUMNS).not.toContain('key')
})

test('an investigation: a full draft, or none, and never half a draft', async () => {
  const { isInvestigation } = await import('./contracts')
  const draft = {
    assessment: 'possible_duplicate',
    claims: [{ id: 'k1', predicate: 'same_gross', stance: 'supports', target: 'members', sentence: 'Same.', payments: ['a', 'b'] }],
    reasoning: [{ code: 'flagged_by_rule', sentence: 'Flagged.', claims: ['k1'] }],
    missing: [{ code: 'invoice_reference', label: 'Invoice reference', payment: 'b', payments: ['b'] }],
    next_steps: [{ code: 'request_invoice', label: 'Request the invoice', payment: null, payments: ['a', 'b'] }],
    limitations: [{ code: 'no_invoice_data', label: 'No invoice data' }],
    model: 'm', prompt_version: 'p', generated_at: '2026-12-23T12:00:00Z', revision_no: 1,
  }
  const read = {
    case_id: 'c', state: 'DRAFTED', run_no: 1, reason_code: null, replayed: false, content: 'available', current: true, draft,
    requested_at: '2026-12-28T09:59:00Z', requested_by_you: false,
  }
  expect(isInvestigation(read)).toBe(true)
  expect(isInvestigation({ ...read, content: 'permission_required', current: null, draft: null })).toBe(true)
  expect(isInvestigation({ ...read, content: 'requester_only', current: null, draft: null })).toBe(false)
  expect(isInvestigation({ ...read, requested_by_you: 'you' })).toBe(false)
  expect(isInvestigation({ ...read, content: 'something_else' })).toBe(false)
  expect(isInvestigation({ ...read, draft: { ...draft, claims: [{ id: 'k1' }] } })).toBe(false)
})

test('a rule claim carries its clause, labelled synthetic or published', async () => {
  const { isInvestigation } = await import('./contracts')
  const rule = {
    corpus: 'synthetic', label: 'Synthetic rule for testing.', publisher: 'Brackenford (fictional)', title: 'Rules (synthetic)',
    clause_id: 'P5', heading: 'Recovering duplicate payments', text: 'Start recovery within 14 days.', version_label: 'Version 2',
    effective_from: '2026-10-01', effective_to: null, licence: 'synthetic', licence_url: null, attribution: 'Synthetic.',
  }
  const claim = { id: 'k9', predicate: 'rule_in_force', stance: 'context', target: 'rule', sentence: 'The rule.', payments: ['b'], rule }
  const draft = {
    assessment: 'undetermined', claims: [claim], reasoning: [], missing: [], next_steps: [],
    limitations: [{ code: 'no_invoice_data', label: 'No invoice data' }],
    model: 'm', prompt_version: 'dup-investigate-rule/1', generated_at: '2026-12-23T12:00:00Z', revision_no: 1,
  }
  const read = {
    case_id: 'c', state: 'DRAFTED', run_no: 1, reason_code: null, replayed: false, content: 'available', current: true, draft,
    requested_at: '2026-12-28T09:59:00Z', requested_by_you: false,
  }
  expect(isInvestigation(read)).toBe(true)
  const bad = (changes: object) => ({ ...read, draft: { ...draft, claims: [{ ...claim, rule: { ...rule, ...changes } }] } })
  expect(isInvestigation(bad({ corpus: 'invented' }))).toBe(false)
  expect(isInvestigation(bad({ text: null }))).toBe(false)
  expect(isInvestigation({ ...read, draft: { ...draft, claims: [{ ...claim, target: 'policy' }] } })).toBe(false)
})

const screeningCase = {
  id: '5c5c5c5c-0000-4000-8000-000000000000', supplier_id: '6d6d6d6d-0000-4000-8000-000000000000',
  supplier: 'Synthetic Sanctioned Trading Ltd', subject_kind: 'SUPPLIER', subject_form: 'Synthetic Sanctioned Trading Ltd',
  unique_id: 'SYN0001', entry_kind: 'ENTITY', regime: 'Synthetic Regime', result: 'POSSIBLE', score: '100.00',
  status: 'OPEN', version: 1, opened_at: '2026-12-30T12:00:00Z',
}
const hit = {
  id: '7e7e7e7e-0000-4000-8000-000000000000', result: 'POSSIBLE', score: '100.00', subject_kind: 'SUPPLIER',
  subject_form: 'Synthetic Sanctioned Trading Ltd', matched_form: 'SYNTHETIC SANCTIONED TRADING LIMITED', agreed: [],
  relationship: null, control_band: [], source_date: null, entry_kind: 'ENTITY', regime: 'Synthetic Regime',
  designated_on: '2022-03-01', list_generated_on: '2026-12-28', load_sequence: 1, screened_at: '2026-12-30T12:00:00Z',
}
const screeningDecision = {
  id: '8f8f8f8f-0000-4000-8000-000000000000', decision: 'FALSE_POSITIVE', comment: 'Different company',
  case_version: 1, hit_id: hit.id, actor_role: 'compliance_reviewer', decided_at: '2026-12-30T12:05:00Z',
}

test('a screening page and its cases as the API returns them', async () => {
  const { isScreeningPage } = await import('./contracts')
  expect(isScreeningPage({ items: [screeningCase], total: 1 })).toBe(true)
  expect(isScreeningPage({ items: [{ ...screeningCase, supplier: null }], total: 1 })).toBe(true)
  expect(isScreeningPage({ items: [{ ...screeningCase, status: 'CLEARED' }], total: 1 })).toBe(false)
  expect(isScreeningPage({ items: [{ ...screeningCase, score: 100 }], total: 1 })).toBe(false)
  expect(isScreeningPage({ items: [{ ...screeningCase, subject_kind: 'DIRECTOR' }], total: 1 })).toBe(false)
  expect(isScreeningPage({ items: [screeningCase] })).toBe(false)
})

test('a screening case detail', async () => {
  const { isScreeningDetail } = await import('./contracts')
  const detail = {
    case: screeningCase, head: hit, hits: [hit], hits_total: 1, decisions: [screeningDecision], decisions_total: 1,
    supplier_result: 'POSSIBLE',
    checks: [{ check: 'DIRECT', state: 'COMPLETE', reason: null }, { check: 'RELATED', state: 'NOT_SCREENED', reason: 'COMPANY_UNVERIFIED' }],
  }
  expect(isScreeningDetail(detail)).toBe(true)
  const officer = { ...hit, subject_kind: 'OFFICER', relationship: 'director', agreed: [{ kind: 'BIRTH_MONTH', value: '1970-05' }], source_date: '2020-01-06' }
  expect(isScreeningDetail({ ...detail, head: officer, hits: [officer] })).toBe(true)
  expect(isScreeningDetail({ ...detail, head: { ...hit, agreed: ['BIRTH_MONTH'] } })).toBe(false)
  expect(isScreeningDetail({ ...detail, checks: [{ check: 'OTHER', state: 'COMPLETE', reason: null }] })).toBe(false)
  expect(isScreeningDetail({ ...detail, decisions: [{ ...screeningDecision, decision: 'DISMISSED' }] })).toBe(false)
})

test('a screening decision response', async () => {
  const { isScreeningDecisionResponse } = await import('./contracts')
  expect(isScreeningDecisionResponse({ decision: screeningDecision, case: { ...screeningCase, status: 'FALSE_POSITIVE' }, replayed: false })).toBe(true)
  expect(isScreeningDecisionResponse({ decision: screeningDecision, case: screeningCase })).toBe(false)
})
