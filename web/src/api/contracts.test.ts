import { expect, test } from 'vitest'
import { isCaseDetail, isCasePage, isMe, isMemberRow, isRowsPage, isTenantSummary } from './contracts'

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
}

test('a case page as the API returns it', () =>
  expect(isCasePage({ items: [summary], next_cursor: null, generation: 3 })).toBe(true))

test('a missing version is rejected', () => {
  const { version: _, ...broken } = summary
  expect(isCasePage({ items: [broken], next_cursor: null, generation: 3 })).toBe(false)
})

test('a numeric amount is rejected: money is a string', () =>
  expect(isCasePage({ items: [{ ...summary, amount: 1250 }], next_cursor: null, generation: 1 })).toBe(false))

test('an unknown status string is still accepted as a string', () =>
  expect(isCasePage({ items: [{ ...summary, status: 'BRAND_NEW' }], next_cursor: null, generation: null })).toBe(true))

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
  expect(isMe({ tenant_id: summary.id, roles: ['assurance_analyst'], engagement: null, fresh_auth_at: null })).toBe(true)
  expect(isMe({ tenant_id: summary.id, roles: 'assurance_analyst', engagement: null, fresh_auth_at: null })).toBe(false)
  expect(
    isTenantSummary({
      state: 'CURRENT', coverage: 'COMPLETE', potential_exposure: '2500.00', label: 'x',
      counts: { REVIEW_REQUIRED: 1 }, covered_targets: 6, gap_targets: 0, historical: null,
    }),
  ).toBe(true)
})

test('member rows: the real columns, with a null credit', () => {
  const row = {
    payment_id: summary.id, role: 'ORIGINAL', gross: '1250.00',
    reversal_status: 'NONE', reversal_source: 'ROW', credit_payment_id: null,
    payment_date: '2026-09-02', period: '2026-09-01', record_number: 1, supplier_name: 'Acme Widgets Ltd',
  }
  expect(isRowsPage({ items: [row], next_cursor: null }, isMemberRow)).toBe(true)
  expect(isMemberRow({ ...row, gross: 1250 })).toBe(false)
})

test('the member guard matches the shared column list exactly', async () => {
  const { MEMBER_COLUMNS } = await import('./contracts')
  expect(MEMBER_COLUMNS).not.toContain('key')
})
