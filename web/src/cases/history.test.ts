import { expect, test } from 'vitest'
import type { DecisionRow, RowsPage } from '../api/contracts'
import { loadHistory } from './history'

// Decisions as the rows endpoint pages them: by ID, not by time.
const row = (id: string, minute: number): DecisionRow => ({
  id, decision: 'BUDGET_HOLDER_QUERY', final: false, case_version: minute, revision_no: 1,
  actor_role: 'assurance_analyst', decided_at: `2026-12-01T10:${String(minute).padStart(2, '0')}:00Z`,
})
const rows = Array.from({ length: 45 }, (_, i) => row(`id-${String((i * 7) % 45).padStart(2, '0')}`, i))
const byId = [...rows].sort((a, b) => a.id.localeCompare(b.id))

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
  expect(history.complete).toBe(true)
  expect(history.rows).toHaveLength(45)
  expect(history.rows.map((r) => r.case_version)).toEqual(Array.from({ length: 45 }, (_, i) => 44 - i))
})

test('a history longer than the bound says it is partial', async () => {
  const { load } = pages(20)
  const history = await loadHistory(load, 30)
  expect(history.complete).toBe(false)
  expect(history.rows.length).toBeGreaterThanOrEqual(30)
})
