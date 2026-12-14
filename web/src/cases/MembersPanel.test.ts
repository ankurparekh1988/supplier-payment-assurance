import { expect, test } from 'vitest'
import type { MemberRow } from '../api/contracts'
import { arrange } from './MembersPanel'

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
