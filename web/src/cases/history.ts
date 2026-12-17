// A case's whole decision history, through the existing paged rows endpoint, in bounded
// batches. The endpoint pages by decision ID, so loaded rows are put in time order.
import type { DecisionRow, RowsPage } from '../api/contracts'

/** As the case view orders its latest decisions: newest first, then by ID. */
export function newestFirst(rows: DecisionRow[]): DecisionRow[] {
  return [...rows].sort((a, b) => Date.parse(b.decided_at) - Date.parse(a.decided_at) || a.id.localeCompare(b.id))
}

/**
 * Load pages from `after` (or the start) until at least max rows or the end.
 *
 * Returns the batch newest first, and the cursor to continue from (null at the end).
 */
export async function loadHistory(
  load: (cursor?: string) => Promise<RowsPage<DecisionRow>>,
  max: number,
  after?: string,
): Promise<{ rows: DecisionRow[]; next: string | null }> {
  const rows: DecisionRow[] = []
  let cursor = after
  do {
    const page = await load(cursor)
    rows.push(...page.items)
    cursor = page.next_cursor ?? undefined
  } while (cursor !== undefined && rows.length < max)
  return { rows: newestFirst(rows), next: cursor ?? null }
}
