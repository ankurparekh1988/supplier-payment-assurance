import { expect, test } from 'vitest'
import type { DecisionRow, RowsPage } from '../api/contracts'
import { loadHistory, newestFirst } from './history'

// Decisions as the rows endpoint pages them: by ID, not by time.
const row = (id: string, minute: number): DecisionRow => ({
  id, decision: 'BUDGET_HOLDER_QUERY', final: false, case_version: minute, revision_no: 1,
  actor_role: 'assurance_analyst', decided_at: `2026-12-01T10:${String(minute).padStart(2, '0')}:00Z`,
})
const rows = Array.from({ length: 45 }, (_, i) => row(`id-${String((i * 7) % 45).padStart(2, '0')}`, i))
const byId = [...rows].sort((a, b) => a.id.localeCompare(b.id))
const newestVersions = Array.from({ length: 45 }, (_, i) => 44 - i)

function pages(size: number) {
  const calls: (string | undefined)[] = []
  const load = async (cursor?: string): Promise<RowsPage<DecisionRow>> => {
    calls.push(cursor)
    const start = cursor === undefined ? 0 : Number(cursor)
    const end = start + size
    return { items: byId.slice(start, end), next_cursor: end < byId.length ? String(end) : null }
  }
  return { load, calls }
}

test('the whole history loads through every page, newest first', async () => {
  const { load, calls } = pages(20)
  const history = await loadHistory(load, 1000)
  expect(calls).toEqual([undefined, '20', '40'])
  expect(history.next).toBeNull()
  expect(history.rows.map((r) => r.case_version)).toEqual(newestVersions)
})

test('a batch stops at its bound and keeps the cursor, so loading can continue to the end', async () => {
  const { load, calls } = pages(20)
  const first = await loadHistory(load, 30)
  expect(first.rows).toHaveLength(40)
  expect(first.next).toBe('40')
  // The next batch starts where the first stopped; nothing is skipped or repeated.
  const rest = await loadHistory(load, 30, first.next ?? undefined)
  expect(calls).toEqual([undefined, '20', '40'])
  expect(rest.next).toBeNull()
  const all = newestFirst([...first.rows, ...rest.rows])
  expect(new Set(all.map((r) => r.id)).size).toBe(45)
  expect(all.map((r) => r.case_version)).toEqual(newestVersions)
})
