// A case's member payments: the original first, then copies by date (the server's order),
// with sorting by date or amount and filters by date and amount range. A case's payments
// are few, so every page is read once and sorting and filtering happen here.
import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { ApiError } from '../api/client'
import type { MemberRow, RowsPage } from '../api/contracts'
import { formatDate, formatMoney, formatMonth, provenanceText } from '../format'
import { todayIso } from '../today'
import { Loader } from '../Loader'
import { Id } from './EvidenceTable'
import { notLoaded, type Place, useLocated } from './located'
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
  /** The payment a citation leads to; following it clears any filter that would hide it. */
  locate: Extract<Place, { kind: 'payment' }> | null
}

export function MembersPanel({ load, showSupplier, showSource, locate }: Props) {
  const [rows, setRows] = useState<MemberRow[] | null>(null)
  const [truncated, setTruncated] = useState(false)
  const [error, setError] = useState(false)
  const [sort, setSort] = useState<Sort>(null)
  const [range, setRange] = useState<Range>(ANY)
  const live = useRef(true)
  const target = useRef<HTMLTableRowElement>(null)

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

  useEffect(() => {
    if (locate !== null) setRange(ANY)
  }, [locate])
  useLocated(locate, target)

  const limits = useMemo(() => bounds(rows ?? [], todayIso()), [rows])
  const issues = useMemo(() => problems(range, limits), [range, limits])
  // A value with a problem is explained under its field and left out of the filter.
  const applied = useMemo(
    () => ({ ...range, ...Object.fromEntries(Object.keys(issues).map((k) => [k, ''])) }) as Range,
    [range, issues],
  )
  const shown = useMemo(() => (rows === null ? [] : arrange(rows, sort, applied)), [rows, sort, applied])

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
        sx={{ display: 'grid', gridTemplateColumns: 'repeat(4, minmax(8rem, 12rem)) auto', gap: 1.5, my: 2, alignItems: 'start' }}
      >
        <Field id="paid-from" label="Paid from" type="date" value={range.from} onChange={field('from')} min={limits.from} max={range.to || limits.to} problem={issues.from} />
        <Field id="paid-to" label="Paid to" type="date" value={range.to} onChange={field('to')} min={range.from || limits.from} max={limits.to} problem={issues.to} />
        <Field id="min-amount" label="Minimum amount" type="number" value={range.min} onChange={field('min')} min="0" max={limits.maxAmount} problem={issues.min} />
        <Field id="max-amount" label="Maximum amount" type="number" value={range.max} onChange={field('max')} min={range.min || '0'} max={limits.maxAmount} problem={issues.max} />
        {filtered && (
          <Button variant="text" onClick={() => setRange(ANY)} sx={{ justifySelf: 'start' }}>
            Clear filters
          </Button>
        )}
      </Box>
      {truncated && <p className="note">Showing the first {MAX_ROWS.toLocaleString('en-GB')} payments; filters apply to these.</p>}
      {locate !== null && !rows.some((r) => r.payment_id === locate.id) && (
        <p className="note" role="status">
          {notLoaded(locate)}
        </p>
      )}
      {filtered && (
        <p className="note" aria-live="polite">
          Showing {shown.length} of {rows.length} payments
        </p>
      )}
      {shown.length === 0 ? (
        <p>No payments match these filters.</p>
      ) : (
        <Table size="small" className="data">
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
              <TableCell scope="col">Company on payment date</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {shown.map((r) => (
              <TableRow
                key={r.payment_id}
                className={[r.role === 'ORIGINAL' && 'original', r.payment_id === locate?.id && 'located'].filter(Boolean).join(' ') || undefined}
                {...(r.payment_id === locate?.id ? { ref: target, tabIndex: -1 } : {})}
              >
                <TableCell component="th" scope="row">
                  <Id value={r.payment_id} />
                </TableCell>
                <TableCell>{r.role === 'ORIGINAL' ? 'Original' : 'Copy'}</TableCell>
                <TableCell>{formatDate(r.payment_date)}</TableCell>
                <TableCell>{formatMonth(r.period)}</TableCell>
                {showSource && <TableCell>{provenanceText(r.provenance, [{ code: r.source, name: r.source_name }])}</TableCell>}
                <TableCell align="right" className="num">
                  {r.record_number}
                </TableCell>
                {showSupplier && <TableCell>{r.supplier_name ?? 'Not named in the data'}</TableCell>}
                <TableCell align="right" className="num">
                  {formatMoney(r.gross)}
                </TableCell>
                <TableCell>{r.reversal_status.toLowerCase().replaceAll('_', ' ')}</TableCell>
                <CompanyCell row={r} />
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </>
  )
}

const ON_DATE: Record<NonNullable<MemberRow['company_on_payment_date']>, string> = {
  BEFORE_INCORPORATION: 'Not yet incorporated',
  EXISTED: 'Existed on this date',
  AFTER_DISSOLUTION: 'Already dissolved',
  UNKNOWN: 'Unknown: dates incomplete',
}
const LINK: Record<NonNullable<MemberRow['company_link']>, string> = {
  AUTO_EXACT_CURRENT: 'auto-linked (exact current name)',
  OPERATOR_CONFIRMED: 'operator-confirmed',
}

/** A member's company status on its payment date, from the company's dates only; the
 * current status is shown apart, never as the status on that date. */
export function companyText(r: MemberRow): { status: string; detail: string | null } {
  if (r.company_number === null || r.company_on_payment_date === null) return { status: 'Not verified', detail: null }
  const parts = [r.company_number]
  if (r.company_status) parts.push(`now ${r.company_status.replaceAll('-', ' ')}`)
  if (r.company_link) parts.push(LINK[r.company_link])
  if (r.company_checked_at) parts.push(`checked ${formatDate(r.company_checked_at)}`)
  return { status: ON_DATE[r.company_on_payment_date], detail: parts.join(' · ') }
}

function CompanyCell({ row }: { row: MemberRow }) {
  const { status, detail } = companyText(row)
  return (
    <TableCell>
      {status}
      {detail && (
        <Box component="span" className="note" sx={{ display: 'block' }}>
          {detail}
        </Box>
      )}
    </TableCell>
  )
}

/** Material UI's sort direction for an ARIA one; none when the column isn't sorted. */
const dir = (direction: 'ascending' | 'descending' | undefined): 'asc' | 'desc' | false =>
  direction === 'ascending' ? 'asc' : direction === 'descending' ? 'desc' : false

/** A small labelled filter field; dates and amounts use the browser's own input, bounded. */
function Field({
  id, label, type, value, onChange, min, max, problem,
}: {
  id: string
  label: string
  type: 'date' | 'number'
  value: string
  onChange: (event: React.ChangeEvent<HTMLInputElement>) => void
  /** The lowest and highest values the browser's picker offers. */
  min: string
  max: string
  /** Why the value isn't applied, shown under the field. */
  problem?: string
}) {
  return (
    <TextField
      id={id}
      size="small"
      label={label}
      type={type}
      value={value}
      onChange={onChange}
      error={problem !== undefined}
      helperText={problem}
      slotProps={{
        inputLabel: { shrink: true },
        htmlInput: type === 'number' ? { inputMode: 'decimal', min, max, step: '0.01' } : { min, max },
      }}
    />
  )
}

export type Bounds = { from: string; to: string; maxAmount: string }

/** The filter limits: the case's own first and last payment dates (never after today) and its largest payment. */
export function bounds(rows: MemberRow[], today: string): Bounds {
  const dates = rows.map((r) => r.payment_date.slice(0, 10)).sort()
  const largest = rows.reduce((top, r) => (Number(r.gross) > Number(top) ? r.gross : top), '0.00')
  const last = dates.at(-1) ?? today
  return { from: dates[0] ?? today, to: last > today ? today : last, maxAmount: largest }
}

const TWO_PLACES = /^\d+(\.\d{1,2})?$/

/** What is wrong with each filter value, if anything; a field with a problem isn't applied. */
export function problems(range: Range, b: Bounds): Partial<Record<keyof Range, string>> {
  const out: Partial<Record<keyof Range, string>> = {}
  const span = `Between ${formatDate(b.from)} and ${formatDate(b.to)}.`
  for (const key of ['from', 'to'] as const) {
    if (range[key] !== '' && (range[key] < b.from || range[key] > b.to)) out[key] = span
  }
  if (out.to === undefined && range.from !== '' && range.to !== '' && range.to < range.from) out.to = 'On or after Paid from.'
  for (const key of ['min', 'max'] as const) {
    const value = range[key].trim()
    if (value === '') continue
    if (value.startsWith('-')) out[key] = '£0.00 or more.'
    else if (!TWO_PLACES.test(value)) out[key] = 'At most 2 decimal places.'
    else if (Number(value) > Number(b.maxAmount)) out[key] = `At most ${formatMoney(b.maxAmount)}, the largest payment.`
  }
  if (out.min === undefined && out.max === undefined && range.min !== '' && range.max !== '' && Number(range.max) < Number(range.min))
    out.max = 'At least the minimum amount.'
  return out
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
