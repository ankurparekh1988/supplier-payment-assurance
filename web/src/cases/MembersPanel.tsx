// A case's member payments: the original first, then copies by date (the server's order),
// with sorting by date or amount and filters by date and amount range. A case's payments
// are few, so every page is read once and sorting and filtering happen here.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError } from '../api/client'
import type { MemberRow, RowsPage } from '../api/contracts'
import { formatDate, formatMoney, formatMonth } from '../format'
import { Loader } from '../Loader'
import { Id } from './EvidenceTable'

// Enough for any real duplicate case; past it, the panel says it shows the first ones.
const MAX_ROWS = 1000

type Sort = { key: 'date' | 'amount'; direction: 'ascending' | 'descending' } | null
type Range = { from: string; to: string; min: string; max: string }
const ANY: Range = { from: '', to: '', min: '', max: '' }

type Props = {
  load: (cursor?: string) => Promise<RowsPage<MemberRow>>
  /** Show the supplier on each row: only when the case's payments name different suppliers. */
  showSupplier: boolean
  /** Show the data source on each row: only when the case spans several sources. */
  showSource: boolean
}

export function MembersPanel({ load, showSupplier, showSource }: Props) {
  const [rows, setRows] = useState<MemberRow[] | null>(null)
  const [truncated, setTruncated] = useState(false)
  const [error, setError] = useState(false)
  const [sort, setSort] = useState<Sort>(null)
  const [range, setRange] = useState<Range>(ANY)
  const live = useRef(true)

  const fetchAll = useCallback(async () => {
    setError(false)
    try {
      const all: MemberRow[] = []
      let cursor: string | undefined
      do {
        const page = await load(cursor)
        all.push(...page.items)
        cursor = page.next_cursor ?? undefined
      } while (cursor !== undefined && all.length < MAX_ROWS)
      if (!live.current) return
      setRows(all.slice(0, MAX_ROWS))
      setTruncated(cursor !== undefined)
    } catch (e) {
      const code = e instanceof ApiError ? e.code : 'unexpected'
      if (live.current && code !== 'stale') setError(true)
    }
  }, [load])

  useEffect(() => {
    live.current = true
    void fetchAll()
    return () => {
      live.current = false
    }
  }, [fetchAll])

  const shown = useMemo(() => (rows === null ? [] : arrange(rows, sort, range)), [rows, sort, range])

  if (error)
    return (
      <p className="problem">
        These payments couldn't be loaded.{' '}
        <button type="button" onClick={() => void fetchAll()}>
          Try again
        </button>
      </p>
    )
  if (rows === null) return <Loader label="Loading payments" />

  const filtered = range !== ANY && Object.values(range).some((v) => v !== '')
  const toggle = (key: 'date' | 'amount'): void =>
    setSort((s) => ({ key, direction: s?.key === key && s.direction === 'ascending' ? 'descending' : 'ascending' }))
  const sorted = (key: 'date' | 'amount') => (sort?.key === key ? sort.direction : undefined)
  const field = (key: keyof Range) => (event: React.ChangeEvent<HTMLInputElement>) =>
    setRange((r) => ({ ...r, [key]: event.target.value }))

  return (
    <>
      <form className="filters compact" aria-label="Filter payments" onSubmit={(e) => e.preventDefault()}>
        <label>
          Paid from
          <input type="date" value={range.from} onChange={field('from')} />
        </label>
        <label>
          Paid to
          <input type="date" value={range.to} onChange={field('to')} />
        </label>
        <label>
          Minimum amount
          <input type="number" inputMode="decimal" min="0" step="0.01" value={range.min} onChange={field('min')} />
        </label>
        <label>
          Maximum amount
          <input type="number" inputMode="decimal" min="0" step="0.01" value={range.max} onChange={field('max')} />
        </label>
        {filtered && (
          <button type="button" className="quiet" onClick={() => setRange(ANY)}>
            Clear filters
          </button>
        )}
      </form>
      {truncated && <p className="note">Showing the first {MAX_ROWS.toLocaleString('en-GB')} payments; filters apply to these.</p>}
      {filtered && (
        <p className="note" aria-live="polite">
          Showing {shown.length} of {rows.length} payments
        </p>
      )}
      {shown.length === 0 ? (
        <p>No payments match these filters.</p>
      ) : (
        <table className="data cards">
          <caption>Payments in this case, the original first</caption>
          <thead>
            <tr>
              <th scope="col">Payment</th>
              <th scope="col">Role</th>
              <th scope="col" aria-sort={sorted('date')}>
                <button type="button" className="sort" onClick={() => toggle('date')}>
                  Date <SortMark direction={sorted('date')} />
                </button>
              </th>
              <th scope="col">Published</th>
              {showSource && <th scope="col">Source</th>}
              <th scope="col" className="num">Record</th>
              {showSupplier && <th scope="col">Supplier</th>}
              <th scope="col" className="num" aria-sort={sorted('amount')}>
                <button type="button" className="sort" onClick={() => toggle('amount')}>
                  Amount <SortMark direction={sorted('amount')} />
                </button>
              </th>
              <th scope="col">Reversal</th>
            </tr>
          </thead>
          <tbody>
            {shown.map((r) => (
              <tr key={r.payment_id} className={r.role === 'ORIGINAL' ? 'original' : undefined}>
                <th scope="row" data-label="Payment">
                  <Id value={r.payment_id} />
                </th>
                <td data-label="Role">{r.role === 'ORIGINAL' ? 'Original' : 'Copy'}</td>
                <td data-label="Date">{formatDate(r.payment_date)}</td>
                <td data-label="Published">{formatMonth(r.period)}</td>
                {showSource && <td data-label="Source">{r.source_name}</td>}
                <td data-label="Record" className="num">
                  {r.record_number}
                </td>
                {showSupplier && <td data-label="Supplier">{r.supplier_name ?? 'Not named in the data'}</td>}
                <td data-label="Amount" className="num">
                  {formatMoney(r.gross)}
                </td>
                <td data-label="Reversal">{r.reversal_status.toLowerCase().replaceAll('_', ' ')}</td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </>
  )
}

function SortMark({ direction }: { direction: 'ascending' | 'descending' | undefined }) {
  return (
    <span aria-hidden="true" className="sort-mark">
      {direction === 'ascending' ? '▲' : direction === 'descending' ? '▼' : '↕'}
    </span>
  )
}

/** Filter by the inclusive date and amount range, then sort; no sort keeps the server's order. */
export function arrange(rows: MemberRow[], sort: Sort, range: Range): MemberRow[] {
  const min = range.min === '' ? null : Number(range.min)
  const max = range.max === '' ? null : Number(range.max)
  const kept = rows.filter((r) => {
    const amount = Number(r.gross)
    return (
      (range.from === '' || r.payment_date >= range.from) &&
      (range.to === '' || r.payment_date <= range.to) &&
      (min === null || amount >= min) &&
      (max === null || amount <= max)
    )
  })
  if (sort === null) return kept
  const sign = sort.direction === 'ascending' ? 1 : -1
  const value = (r: MemberRow): number | string => (sort.key === 'date' ? r.payment_date : Number(r.gross))
  // Array.prototype.sort is stable, so ties keep the server's order.
  return [...kept].sort((a, b) => (value(a) < value(b) ? -sign : value(a) > value(b) ? sign : 0))
}
