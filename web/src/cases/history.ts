// A case's whole decision history, through the existing paged rows endpoint. The endpoint
// pages by decision ID, so the rows are put in time order once they are all here.
import type { DecisionRow, RowsPage } from '../api/contracts'

/** Load every page up to max rows; complete is false if more remained. */
export async function loadHistory(
  load: (cursor?: string) => Promise<RowsPage<DecisionRow>>,
  max: number,
): Promise<{ rows: DecisionRow[]; complete: boolean }> {
  const rows: DecisionRow[] = []
  let cursor: string | undefined
  do {
    const page = await load(cursor)
    rows.push(...page.items)
    cursor = page.next_cursor ?? undefined
  } while (cursor !== undefined && rows.length < max)
  // As the case view orders its latest decisions: newest first, then by ID.
  rows.sort((a, b) => Date.parse(b.decided_at) - Date.parse(a.decided_at) || a.id.localeCompare(b.id))
  return { rows, complete: cursor === undefined }
}
