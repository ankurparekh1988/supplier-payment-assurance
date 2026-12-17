import { expect, test } from 'vitest'
import type { MemberRow } from '../api/contracts'
import { arrange, bounds, problems } from './MembersPanel'

const row = (id: string, date: string, gross: string, role = 'COPY'): MemberRow => ({
  payment_id: id, role, gross, reversal_status: 'NONE', reversal_source: 'ROW', credit_payment_id: null,
  payment_date: date, period: `${date.slice(0, 7)}-01`, record_number: 1, supplier_name: 'Acme Widgets Ltd',
  source: 'leeds-spending', provenance: 'SYNTHETIC', source_name: 'Leeds City Council',
})
const ANY = { from: '', to: '', min: '', max: '' }
const rows = [row('a', '2026-09-02', '1250.00', 'ORIGINAL'), row('b', '2026-09-08', '99.50'), row('c', '2026-09-05', '1250.00')]
const ids = (r: MemberRow[]): string[] => r.map((x) => x.payment_id)

test('no sort keeps the server order', () => expect(ids(arrange(rows, null, ANY))).toEqual(['a', 'b', 'c']))

test('dates sort both ways', () => {
  expect(ids(arrange(rows, { key: 'date', direction: 'ascending' }, ANY))).toEqual(['a', 'c', 'b'])
  expect(ids(arrange(rows, { key: 'date', direction: 'descending' }, ANY))).toEqual(['b', 'c', 'a'])
})

test('amounts sort as numbers, not text, and ties keep the server order', () =>
  expect(ids(arrange(rows, { key: 'amount', direction: 'ascending' }, ANY))).toEqual(['b', 'a', 'c']))

test('date and amount bounds are inclusive', () => {
  expect(ids(arrange(rows, null, { ...ANY, from: '2026-09-05' }))).toEqual(['b', 'c'])
  expect(ids(arrange(rows, null, { ...ANY, to: '2026-09-05' }))).toEqual(['a', 'c'])
  expect(ids(arrange(rows, null, { ...ANY, min: '1250' }))).toEqual(['a', 'c'])
  expect(ids(arrange(rows, null, { ...ANY, max: '99.50' }))).toEqual(['b'])
})

test("the filters are bounded by the case's own payments, never later than today", () => {
  expect(bounds(rows, '2026-12-16')).toEqual({ from: '2026-09-02', to: '2026-09-08', maxAmount: '1250.00' })
  // A payment dated after today can't widen the range past today.
  expect(bounds([row('z', '2027-01-05', '10.00')], '2026-12-16').to).toBe('2026-12-16')
})

test('values outside the bounds, or in the wrong order, are explained and not applied', () => {
  const b = bounds(rows, '2026-12-16')
  expect(problems({ ...ANY, from: '2026-08-01' }, b).from).toBe('Between 02/09/2026 and 08/09/2026.')
  expect(problems({ ...ANY, from: '2026-09-06', to: '2026-09-05' }, b).to).toBe('On or after Paid from.')
  expect(problems({ ...ANY, min: '-1' }, b).min).toBe('£0.00 or more.')
  expect(problems({ ...ANY, max: '1250.001' }, b).max).toBe('At most 2 decimal places.')
  expect(problems({ ...ANY, max: '5000' }, b).max).toBe('At most £1,250.00, the largest payment.')
  expect(problems({ ...ANY, min: '900', max: '100' }, b).max).toBe('At least the minimum amount.')
  expect(problems({ ...ANY, from: '2026-09-03', min: '0', max: '1250' }, b)).toEqual({})
})
