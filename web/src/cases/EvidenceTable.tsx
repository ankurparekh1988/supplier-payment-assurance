// One accessible, paged table for any evidence rows (members, flags, decisions, links).
// The first page loads when the table first mounts, which is when its tab first opens.
import { Loader } from '../Loader'
import { type ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { searchState, type Place, useLocated } from './located'
import { ApiError } from '../api/client'
import type { RowsPage } from '../api/contracts'
import Button from '@mui/material/Button'
import Table from '@mui/material/Table'
import TableBody from '@mui/material/TableBody'
import TableCell from '@mui/material/TableCell'
import TableHead from '@mui/material/TableHead'
import TableRow from '@mui/material/TableRow'

export type Column<Row> = { header: string; render: (row: Row) => ReactNode; numeric?: boolean; rowHeader?: boolean }

type Props<Row> = {
  caption: string
  columns: Column<Row>[]
  load: (cursor?: string) => Promise<RowsPage<Row>>
  empty: string
  rowKey: (row: Row) => string
  /** The place a citation leads to, and whether a row is it; pages load until it is found. */
  locate?: { place: Place; match: (row: Row) => boolean } | null
  /** What to say when every page is loaded and the cited row isn't among them. */
  absent?: string
}

export function EvidenceTable<Row>({ caption, columns, load, empty, rowKey, locate = null, absent }: Props<Row>) {
  const [rows, setRows] = useState<Row[] | null>(null)
  const [next, setNext] = useState<string | null>(null)
  // The page that failed, so "Try again" resumes there and a citation's search goes on.
  const [failed, setFailed] = useState<{ cursor?: string } | null>(null)
  const [loading, setLoading] = useState(false)
  // Each loader (a case as loaded) is a generation; a request counts only for its own.
  const generation = useRef(0)
  const pending = useRef<number | null>(null)
  const target = useRef<HTMLTableRowElement>(null)

  const fetchPage = useCallback(
    async (cursor?: string) => {
      const mine = generation.current
      // One page at a time: "Show more" during a citation's search never loads it twice.
      if (pending.current === mine) return
      pending.current = mine
      setLoading(true)
      setFailed(null)
      try {
        const page = await load(cursor)
        if (mine !== generation.current) return // a refreshed case's rows aren't overwritten
        setRows((old) => (cursor === undefined ? page.items : [...(old ?? []), ...page.items]))
        setNext(page.next_cursor)
      } catch (e) {
        const code = e instanceof ApiError ? e.code : 'unexpected'
        if (mine === generation.current && code !== 'stale') setFailed({ cursor })
      } finally {
        if (mine === generation.current) {
          pending.current = null
          setLoading(false)
        }
      }
    },
    [load],
  )

  useEffect(() => {
    void fetchPage()
    return () => {
      generation.current += 1
    }
  }, [fetchPage])

  const missing = locate !== null && rows !== null && !rows.some(locate.match)
  useEffect(() => {
    if (missing && next !== null && failed === null && !loading) void fetchPage(next)
  }, [missing, next, failed, loading, fetchPage])
  useLocated(locate?.place ?? null, target)

  if (failed !== null)
    return (
      <p className="problem">
        These rows couldn't be loaded.{' '}
        <Button variant="outlined" size="small" onClick={() => void fetchPage(failed.cursor)}>
          Try again
        </Button>
      </p>
    )
  if (rows === null) return <Loader label={`Loading ${caption.toLowerCase()}`} />
  if (rows.length === 0) return <p>{empty}</p>
  const search = locate === null ? null : searchState(!missing, rows.length, next)
  return (
    <>
      {search === 'absent' && absent !== undefined && (
        <p className="note" role="status">
          {absent}
        </p>
      )}
      <Table size="small" className="data">
        <caption className="visually-hidden">{caption}</caption>
        <TableHead>
          <TableRow>
            {columns.map((c) => (
              <TableCell key={c.header} scope="col" align={c.numeric ? 'right' : undefined}>
                {c.header}
              </TableCell>
            ))}
          </TableRow>
        </TableHead>
        <TableBody>
          {rows.map((row) => (
            <TableRow key={rowKey(row)} {...(locate?.match(row) ? { ref: target, tabIndex: -1, className: 'located' } : {})}>
              {columns.map((c) => (
                <TableCell
                  key={c.header}
                  component={c.rowHeader ? 'th' : undefined}
                  scope={c.rowHeader ? 'row' : undefined}
                 
                  align={c.numeric ? 'right' : undefined}
                  className={c.numeric ? 'num' : undefined}
                >
                  {c.render(row)}
                </TableCell>
              ))}
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {next !== null && (
        <Button variant="outlined" sx={{ mt: 1 }} disabled={loading} onClick={() => void fetchPage(next)}>
          Show more
        </Button>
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
