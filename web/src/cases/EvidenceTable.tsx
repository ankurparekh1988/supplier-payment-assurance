// One accessible, paged table for any evidence rows (members, flags, decisions, links).
// The first page loads when the table first mounts, which is when its tab first opens.
import { Loader } from '../Loader'
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { ApiError } from '../api/client'
import type { RowsPage } from '../api/contracts'

export type Column<Row> = { header: string; render: (row: Row) => ReactNode; numeric?: boolean; rowHeader?: boolean }

type Props<Row> = {
  caption: string
  columns: Column<Row>[]
  load: (cursor?: string) => Promise<RowsPage<Row>>
  empty: string
  rowKey: (row: Row) => string
}

export function EvidenceTable<Row>({ caption, columns, load, empty, rowKey }: Props<Row>) {
  const [rows, setRows] = useState<Row[] | null>(null)
  const [next, setNext] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const live = useRef(true)

  const fetchPage = useCallback(
    async (cursor?: string) => {
      setError(null)
      try {
        const page = await load(cursor)
        if (!live.current) return
        setRows((old) => (cursor === undefined ? page.items : [...(old ?? []), ...page.items]))
        setNext(page.next_cursor)
      } catch (e) {
        const code = e instanceof ApiError ? e.code : 'unexpected'
        if (live.current && code !== 'stale') setError("These rows couldn't be loaded.")
      }
    },
    [load],
  )

  useEffect(() => {
    live.current = true
    void fetchPage()
    return () => {
      live.current = false
    }
  }, [fetchPage])

  if (error !== null)
    return (
      <p className="problem">
        {error}{' '}
        <button type="button" onClick={() => void fetchPage()}>
          Try again
        </button>
      </p>
    )
  if (rows === null) return <Loader label={`Loading ${caption.toLowerCase()}`} />
  if (rows.length === 0) return <p>{empty}</p>
  return (
    <>
      <table className="data cards">
        <caption>{caption}</caption>
        <thead>
          <tr>
            {columns.map((c) => (
              <th key={c.header} scope="col" className={c.numeric ? 'num' : undefined}>
                {c.header}
              </th>
            ))}
          </tr>
        </thead>
        <tbody>
          {rows.map((row) => (
            <tr key={rowKey(row)}>
              {columns.map((c) =>
                c.rowHeader ? (
                  <th key={c.header} scope="row" data-label={c.header}>
                    {c.render(row)}
                  </th>
                ) : (
                  <td key={c.header} data-label={c.header} className={c.numeric ? 'num' : undefined}>
                    {c.render(row)}
                  </td>
                ),
              )}
            </tr>
          ))}
        </tbody>
      </table>
      {next !== null && (
        <button type="button" onClick={() => void fetchPage(next)}>
          Show more
        </button>
      )}
    </>
  )
}

/** A short ID with its full value as the accessible name. */
export function Id({ value }: { value: string }) {
  return (
    <span aria-label={value} title={value}>
      {value.slice(0, 8)}
    </span>
  )
}
