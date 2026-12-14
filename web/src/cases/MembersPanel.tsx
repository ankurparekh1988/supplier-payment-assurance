// A case's member payments: the original first, then copies by date (the server's order),
// with sorting by date or amount and filters by date and amount range. A case's payments
// are few, so every page is read once and sorting and filtering happen here.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError } from '../api/client'
import type { MemberRow, RowsPage } from '../api/contracts'
import { formatDate, formatMoney, formatMonth, provenanceText } from '../format'
import { Loader } from '../Loader'
import { Id } from './EvidenceTable'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Table from '@mui/material/Table'
import TableBody from '@mui/material/TableBody'
import TableCell from '@mui/material/TableCell'
import TableHead from '@mui/material/TableHead'
import TableRow from '@mui/material/TableRow'
import TableSortLabel from '@mui/material/TableSortLabel'
import TextField from '@mui/material/TextField'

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
        <Button variant="outlined" size="small" onClick={() => void fetchAll()}>
          Try again
        </Button>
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
      <Box
        component="form"
        aria-label="Filter payments"
        onSubmit={(e: React.FormEvent) => e.preventDefault()}
        sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr 1fr', sm: 'repeat(4, minmax(8rem, 12rem)) auto' }, gap: 1.5, my: 2, alignItems: 'center' }}
      >
        <Field id="paid-from" label="Paid from" type="date" value={range.from} onChange={field('from')} />
        <Field id="paid-to" label="Paid to" type="date" value={range.to} onChange={field('to')} />
        <Field id="min-amount" label="Minimum amount" type="number" value={range.min} onChange={field('min')} />
        <Field id="max-amount" label="Maximum amount" type="number" value={range.max} onChange={field('max')} />
        {filtered && (
          <Button variant="text" onClick={() => setRange(ANY)} sx={{ justifySelf: 'start' }}>
            Clear filters
          </Button>
        )}
      </Box>
      {truncated && <p className="note">Showing the first {MAX_ROWS.toLocaleString('en-GB')} payments; filters apply to these.</p>}
      {filtered && (
        <p className="note" aria-live="polite">
          Showing {shown.length} of {rows.length} payments
        </p>
      )}
      {shown.length === 0 ? (
        <p>No payments match these filters.</p>
      ) : (
        <Table size="small" className="data cards">
          <caption className="visually-hidden">Payments in this case, the original first</caption>
          <TableHead>
            <TableRow>
              <TableCell scope="col">Payment</TableCell>
              <TableCell scope="col">Role</TableCell>
              <TableCell scope="col" sortDirection={dir(sorted('date'))}>
                <TableSortLabel active={sort?.key === 'date'} direction={dir(sorted('date')) || 'asc'} onClick={() => toggle('date')}>
                  Date
                </TableSortLabel>
              </TableCell>
              <TableCell scope="col">Published</TableCell>
              {showSource && <TableCell scope="col">Source</TableCell>}
              <TableCell scope="col" align="right">Record</TableCell>
              {showSupplier && <TableCell scope="col">Supplier</TableCell>}
              <TableCell scope="col" align="right" sortDirection={dir(sorted('amount'))}>
                <TableSortLabel active={sort?.key === 'amount'} direction={dir(sorted('amount')) || 'asc'} onClick={() => toggle('amount')}>
                  Amount
                </TableSortLabel>
              </TableCell>
              <TableCell scope="col">Reversal</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {shown.map((r) => (
              <TableRow key={r.payment_id} className={r.role === 'ORIGINAL' ? 'original' : undefined}>
                <TableCell component="th" scope="row" data-label="Payment">
                  <Id value={r.payment_id} />
                </TableCell>
                <TableCell data-label="Role">{r.role === 'ORIGINAL' ? 'Original' : 'Copy'}</TableCell>
                <TableCell data-label="Date">{formatDate(r.payment_date)}</TableCell>
                <TableCell data-label="Published">{formatMonth(r.period)}</TableCell>
                {showSource && <TableCell data-label="Source">{provenanceText(r.provenance, [{ code: r.source, name: r.source_name }])}</TableCell>}
                <TableCell data-label="Record" align="right" className="num">
                  {r.record_number}
                </TableCell>
                {showSupplier && <TableCell data-label="Supplier">{r.supplier_name ?? 'Not named in the data'}</TableCell>}
                <TableCell data-label="Amount" align="right" className="num">
                  {formatMoney(r.gross)}
                </TableCell>
                <TableCell data-label="Reversal">{r.reversal_status.toLowerCase().replaceAll('_', ' ')}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </>
  )
}

/** Material UI's sort direction for an ARIA one; none when the column isn't sorted. */
const dir = (direction: 'ascending' | 'descending' | undefined): 'asc' | 'desc' | false =>
  direction === 'ascending' ? 'asc' : direction === 'descending' ? 'desc' : false

/** A small labelled filter field; dates and amounts use the browser's own input. */
function Field({
  id, label, type, value, onChange,
}: {
  id: string
  label: string
  type: 'date' | 'number'
  value: string
  onChange: (event: React.ChangeEvent<HTMLInputElement>) => void
}) {
  return (
    <TextField
      id={id}
      size="small"
      label={label}
      type={type}
      value={value}
      onChange={onChange}
      slotProps={{
        inputLabel: { shrink: true },
        htmlInput: type === 'number' ? { inputMode: 'decimal', min: '0', step: '0.01' } : {},
      }}
    />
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
