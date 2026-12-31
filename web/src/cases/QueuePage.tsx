// The tenant's case queue: what the evidence covers, the labelled potential exposure, and
// the cases as the API ranks them. Search and filters map one to one to the API's query;
// pages move with the API's cursor, one page at a time.
import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient, type CaseQuery } from '../api/client'
import type { CaseSummary, TenantSummary } from '../api/contracts'
import { useAnnounce } from '../announce'
import { exposureNote, formatMoney, label, provenanceText, shortId } from '../format'
import { FilterToolbar, GROUP } from '../forms/FilterToolbar'
import { Loader } from '../Loader'
import { exposureSplit } from './exposure'
import { PageContainer, RECOVERY } from '../PageContainer'
import { RecoverySwitch, SeparateFigures } from './RecoveryHeader'
import { caseHref } from '../routes'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Pagination from '@mui/material/Pagination'
import { reachablePages } from './paging'
import Paper from '@mui/material/Paper'
import Table from '@mui/material/Table'
import TableBody from '@mui/material/TableBody'
import TableCell from '@mui/material/TableCell'
import TableContainer from '@mui/material/TableContainer'
import TableHead from '@mui/material/TableHead'
import TableRow from '@mui/material/TableRow'
import TextField from '@mui/material/TextField'
import Typography from '@mui/material/Typography'

type Props = { client: ApiClient; focus: boolean; limit: number | undefined }

type Filters = { status: string; family: string; severity: string; source: string; q: string }
const OPEN = ''
const NONE: Filters = { status: OPEN, family: '', severity: '', source: '', q: '' }
// Cases per page when the route doesn't set one, and the choices offered.
const PAGE_SIZE = 20
const SIZES = [20, 50, 100]

type Load =
  | { kind: 'loading' }
  | {
      kind: 'ready'
      items: CaseSummary[]
      generation: number | null
      /** Cases matching the filters, as the server counted them with this page. */
      total: number
      /** Zero-based. */
      page: number
      busy: boolean
    }
  | { kind: 'error'; code: string }

/** Plain words for a refusal or failure the queue can't recover from by itself. */
export function queueError(code: string): string {
  if (code === 'forbidden') return "Your role can't view cases."
  if (code === 'not_found') return 'Case review isn’t available for your organisation.'
  return "The case list couldn't be loaded."
}

export function QueuePage({ client, focus, limit }: Props) {
  const [size, setSize] = useState(limit ?? PAGE_SIZE)
  const [filters, setFilters] = useState<Filters>(NONE)
  const [draft, setDraft] = useState('')
  const [summary, setSummary] = useState<TenantSummary | { error: string } | null>(null)
  const [load, setLoad] = useState<Load>({ kind: 'loading' })
  const [notice, setNotice] = useState<string | null>(null)
  const announce = useAnnounce()
  // Each search or filter change starts a new load; an answer for an older one is dropped.
  const seq = useRef(0)

  const query = useCallback(
    (page: number): CaseQuery => ({
      status: filters.status === OPEN ? undefined : [filters.status],
      family: filters.family || undefined,
      severity: filters.severity || undefined,
      source: filters.source || undefined,
      q: filters.q || undefined,
      limit: size,
      offset: page * size,
    }),
    [filters, size],
  )

  const first = useCallback(async () => {
    const mine = ++seq.current
    setLoad({ kind: 'loading' })
    try {
      const page = await client.cases(query(0))
      if (mine === seq.current)
        setLoad({ kind: 'ready', items: page.items, generation: page.generation, total: page.total ?? page.items.length, page: 0, busy: false })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }, [client, query])

  useEffect(() => {
    void first()
  }, [first])

  useEffect(() => {
    let live = true
    client.summary().then(
      (s) => live && setSummary(s),
      (error: unknown) => live && setSummary({ error: error instanceof ApiError ? error.code : 'unexpected' }),
    )
    return () => {
      live = false
    }
  }, [client])

  // Open a numbered page. Pages of different builds can't be mixed: a rebuild since the
  // first page (or a page that no longer exists) restarts the queue.
  const goTo = async (target: number): Promise<void> => {
    if (load.kind !== 'ready' || load.busy || target === load.page) return
    const mine = seq.current
    setLoad({ ...load, busy: true })
    try {
      const page = await client.cases(query(target))
      if (mine !== seq.current) return
      if (page.generation !== load.generation || page.total === null) {
        setNotice('The evidence was rebuilt; showing the queue from the start.')
        await first()
        return
      }
      setLoad({ ...load, items: page.items, total: page.total, page: target, busy: false })
      announce(`Page ${target + 1} of cases`)
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }

  const change = (key: keyof Filters) => (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => {
    setNotice(null)
    setFilters((f) => ({ ...f, [key]: event.target.value }))
  }

  const search = (text: string): void => {
    setNotice(null)
    setDraft(text)
    setFilters((f) => ({ ...f, q: text.trim() }))
  }

  const sources = summary !== null && !('error' in summary) ? summary.sources : []
  const searching = filters.q !== ''
  // Any filter away from the default (open cases, everything else unset).
  const narrowed = (Object.keys(NONE) as (keyof Filters)[]).some((k) => filters[k] !== NONE[k])


  return (
    <>
      <PageContainer title="Duplicate recovery review" subtitle="Review potential duplicate supplier payments within your organisation." trail={RECOVERY} focus={focus} />
      <RecoverySwitch current="duplicates" />
      <EvidenceBanner summary={summary} />
      {/* The server searches every case the organisation holds, so the note says so. */}
      <FilterToolbar label="Find cases" note="Searches all of your organisation's cases, not only this page.">
        <Box
          component="form"
          role="search"
          onSubmit={(e: React.FormEvent) => {
            e.preventDefault()
            search(draft)
          }}
          sx={GROUP}
        >
          <TextField
            type="search"
            size="small"
            label="Search"
            placeholder="Case ID or supplier name"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            slotProps={{ htmlInput: { 'aria-label': 'Search cases', maxLength: 100 }, inputLabel: { shrink: true } }}
            sx={{ width: '22rem' }}
          />
          <Button type="submit" variant="contained">
            Search
          </Button>
          {(searching || draft !== '') && (
            <Button type="button" variant="outlined" onClick={() => search('')}>
              Clear search
            </Button>
          )}
        </Box>
        <Box
          component="form"
          aria-label="Filter cases"
          onSubmit={(e: React.FormEvent) => e.preventDefault()}
          sx={GROUP}
        >
          <Choice id="filter-status" label="Status" value={filters.status} onChange={change('status')}>
            <option value={OPEN}>Open</option>
            {['REVIEW_REQUIRED', 'INCOMPLETE', 'CONFIRMED_BY_HUMAN', 'DISMISSED_BY_HUMAN', 'SUPERSEDED'].map((s) => (
              <option key={s} value={s}>
                {label('status', s)}
              </option>
            ))}
          </Choice>
          <Choice id="filter-family" label="Family" value={filters.family} onChange={change('family')}>
            <option value="">All</option>
            <option value="SAME_SUPPLIER">{label('family', 'SAME_SUPPLIER')}</option>
            <option value="NEAR_ALIAS">{label('family', 'NEAR_ALIAS')}</option>
          </Choice>
          <Choice id="filter-severity" label="Severity" value={filters.severity} onChange={change('severity')}>
            <option value="">All</option>
            {['HIGH', 'MEDIUM', 'LOW'].map((s) => (
              <option key={s} value={s}>
                {label('severity', s)}
              </option>
            ))}
          </Choice>
          {/* Only worth a control when the evidence holds more than one council's data. */}
          {sources.length > 1 && (
            <Choice id="filter-source" label="Data source" value={filters.source} onChange={change('source')}>
              <option value="">All</option>
              {sources.map((x) => (
                <option key={x.code} value={x.code}>
                  {x.name}
                </option>
              ))}
            </Choice>
          )}
        </Box>
      </FilterToolbar>
      {notice && <p className="notice-line">{notice}</p>}
      {load.kind === 'loading' && <Loader label="Loading cases" />}
      {load.kind === 'error' && (
        <p className="problem">
          {queueError(load.code)}{' '}
          {load.code !== 'forbidden' && (
            <Button variant="outlined" size="small" onClick={() => void first()}>
              Try again
            </Button>
          )}
        </p>
      )}
      {load.kind === 'ready' && load.items.length === 0 && (
        <Typography sx={{ my: 3 }}>
          {searching ? 'No cases match this search.' : narrowed ? 'No cases match these filters.' : 'No cases are open for review.'}
        </Typography>
      )}
      {load.kind === 'ready' && load.items.length > 0 && (
        <Paper variant="outlined">
          <TableContainer>
            <Table size="small" className="data" aria-busy={load.busy}>
              <caption className="visually-hidden">Cases, highest severity and potential exposure first</caption>
              <TableHead>
                <TableRow>
                  <TableCell scope="col">Case ID</TableCell>
                  <TableCell scope="col">Supplier</TableCell>
                  <TableCell scope="col">Data source</TableCell>
                  <TableCell scope="col">Severity</TableCell>
                  <TableCell scope="col" align="right">Amount</TableCell>
                  <TableCell scope="col" align="right">Payments</TableCell>
                  <TableCell scope="col" align="right">Potential exposure</TableCell>
                  <TableCell scope="col">Evidence</TableCell>
                  <TableCell scope="col">Status</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {load.items.map((c) => (
                  <TableRow key={c.id} hover>
                    <TableCell component="th" scope="row">
                      <a href={caseHref(c.id)} aria-label={`Case ${c.id}`} className="mono">
                        {shortId(c.id)}
                      </a>
                    </TableCell>
                    <TableCell>{suppliersText(c.suppliers)}</TableCell>
                    <TableCell>{provenanceText(c.provenance, c.sources)}</TableCell>
                    <TableCell>{label('severity', c.severity)}</TableCell>
                    <TableCell align="right" className="num">
                      {formatMoney(c.amount)}
                    </TableCell>
                    <TableCell align="right" className="num">
                      {c.members}
                    </TableCell>
                    <TableCell align="right" className="num">
                      {formatMoney(c.potential_exposure)}
                    </TableCell>
                    <TableCell>{evidenceText(c)}</TableCell>
                    <TableCell>{label('status', c.status)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          {load.total > size && (
            <Pager
              page={load.page}
              size={size}
              total={load.total}
              shown={load.items.length}
              busy={load.busy}
              onPage={(target) => void goTo(target)}
              onSize={(next) => {
                setNotice(null)
                setSize(next)
              }}
            />
          )}
        </Paper>
      )}
    </>
  )
}

/** Numbered pages, centred: First, Previous, the numbers, Next, Last; the range on the
 * left and cases per page on the right. Shown only when the cases fill more than a page. */
export function Pager(props: {
  page: number
  size: number
  total: number
  shown: number
  busy: boolean
  onPage: (page: number) => void
  onSize: (size: number) => void
}) {
  const { page, size, total, shown, busy, onPage, onSize } = props
  const from = page * size + 1
  const { count, capped } = reachablePages(total, size)
  return (
    <Box
      component="nav"
      aria-label="Case pages"
      sx={{
        display: 'grid', alignItems: 'center', gap: 2, px: 2, py: 1.5, borderTop: 1, borderColor: 'divider',
        gridTemplateColumns: '1fr auto 1fr',
      }}
    >
      <span className="caption">
        {from}–{from + shown - 1} of {total}
      </span>
      <Pagination
        page={page + 1}
        count={count}
        onChange={(_, next) => onPage(next - 1)}
        disabled={busy}
        shape="rounded"
        variant="outlined"
        color="primary"
        showFirstButton
        showLastButton
        siblingCount={1}
        getItemAriaLabel={(type, n) =>
          type === 'page' ? `Page ${n}` : `${type[0].toUpperCase()}${type.slice(1)} page`
        }
      />
      <Box sx={{ display: 'flex', alignItems: 'center', gap: 1, justifySelf: { md: 'end' } }}>
        <span className="caption">Items per page</span>
        <TextField
          select
          size="small"
          value={size}
          onChange={(e) => onSize(Number(e.target.value))}
          slotProps={{ select: { native: true }, htmlInput: { 'aria-label': 'Cases per page' } }}
        >
          {[...new Set([...SIZES, size])].sort((a, b) => a - b).map((n) => (
            <option key={n} value={n}>
              {n}
            </option>
          ))}
        </TextField>
      </Box>
      {capped && (
        <Box component="p" className="caption" sx={{ gridColumn: '1 / -1', m: 0, textAlign: 'center' }}>
          Pages up to {count} are listed. Search or filter to reach the rest of the {total} cases.
        </Box>
      )}
    </Box>
  )
}

/** A labelled native select: real options on every device, sized to the form. */
export function Choice({
  id, label: text, value, onChange, children,
}: {
  id: string
  label: string
  value: string
  onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => void
  children: React.ReactNode
}) {
  return (
    <TextField
      id={id}
      select
      size="small"
      label={text}
      value={value}
      onChange={onChange}
      slotProps={{ select: { native: true }, inputLabel: { shrink: true } }}
      sx={{ width: '11rem' }}
    >
      {children}
    </TextField>
  )
}

/** A case's supplier names; a blank or redacted supplier has none to show. */
export function suppliersText(names: string[]): string {
  return names.length === 0 ? 'Not named in the data' : names.join(', ')
}

/** A case's evidence state in words. */
export function evidenceText(c: Pick<CaseSummary, 'evidence_current' | 'incomplete_reasons'>): string {
  if (c.incomplete_reasons.length > 0) return `Incomplete: ${c.incomplete_reasons.map((r) => r.toLowerCase().replaceAll('_', ' ')).join(', ')}`
  return c.evidence_current ? 'Current' : 'Not current'
}

// Whether the cases reflect every import, in plain words: the value, then what it means.
const STATE_VALUE: Record<string, string> = { CURRENT: 'Up to date', REBUILDING: 'Rebuilding', STALE: 'Out of date', NONE: 'None' }
const STATE_TEXT: Record<string, string> = {
  CURRENT: 'Cases reflect all data loaded.',
  REBUILDING: 'Evidence is being rebuilt; figures return when it finishes.',
  STALE: 'Newer data has arrived; figures return after the next rebuild.',
  NONE: 'No case evidence yet.',
}

/** What the months-checked count means. Coverage is partial when a month is missing, or
 *  when a case needs a neighbouring month that hasn't been loaded. */
function monthsNote(coverage: string, gaps: number): string {
  if (gaps > 0) return `${gaps} ${gaps === 1 ? 'month' : 'months'} missing: results may be incomplete.`
  if (coverage === 'PARTIAL') return "Some cases need a month that isn't loaded yet."
  return 'All expected months loaded.'
}

function EvidenceBanner({ summary }: { summary: TenantSummary | { error: string } | null }) {
  return (
    <Box component="section" aria-label="Case evidence" sx={{ mb: 3 }}>
      {summary === null && <Loader label="Loading evidence" />}
      {/* A refused role is said once, by the list below. */}
      {summary !== null && 'error' in summary && summary.error !== 'forbidden' && <p>{queueError(summary.error)}</p>}
      {summary !== null && !('error' in summary) && <SummaryCards s={summary} />}
    </Box>
  )
}

/** One summary metric: title, value (a dash when the server has none) and a caption. */
function Metric({ title, value, caption }: { title: string; value: string; caption: string }) {
  return (
    <Paper variant="outlined" sx={{ p: 2, minWidth: 0 }}>
      <Typography component="h3" variant="h3">
        {title}
      </Typography>
      <p className="metric-value" style={{ margin: '8px 0' }}>
        {value}
      </p>
      <p className="caption" style={{ margin: 0 }}>
        {caption}
      </p>
    </Paper>
  )
}

function SummaryCards({ s }: { s: TenantSummary }) {
  const periods = s.covered_targets + s.gap_targets
  // The card shows what is still open; decisions move their cases' exposure beside it.
  const split = exposureSplit(s.exposure_by_status)
  const decided = split.decided.map(([status, amount]) => `${formatMoney(amount)} ${label('status', status).toLowerCase()}`).join(' · ')
  const n = (k: string): number => s.counts[k] ?? 0
  const current = s.state === 'CURRENT'
  return (
    <>
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: 'repeat(4, 1fr)' }}>
        <Metric
          title="Potential exposure"
          value={s.potential_exposure !== null ? formatMoney(split.open) : '—'}
          caption={s.potential_exposure !== null && decided !== '' ? `Open cases. ${decided}. ${exposureNote(s.provenance)}` : exposureNote(s.provenance)}
        />
        <Metric
          title="Cases to review"
          value={current ? String(n('REVIEW_REQUIRED')) : '—'}
          caption={
            current
              ? `${n('INCOMPLETE')} incomplete · ${n('CONFIRMED_BY_HUMAN')} confirmed · ${n('DISMISSED_BY_HUMAN')} dismissed`
              : 'Shown when evidence is up to date'
          }
        />
        <Metric
          title="Months checked"
          value={s.coverage !== null ? `${s.covered_targets} of ${periods}` : '—'}
          caption={s.coverage !== null ? monthsNote(s.coverage, s.gap_targets) : 'Shown when evidence is up to date'}
        />
        <Metric title="Evidence status" value={STATE_VALUE[s.state] ?? label('state', s.state)} caption={STATE_TEXT[s.state] ?? 'From the latest evidence build'} />
      </Box>
      <p className="caption" style={{ margin: '12px 0 0' }}>
        {s.potential_exposure !== null ? `Total ${formatMoney(s.potential_exposure)}: ${s.label}` : s.label}
      </p>
      <SeparateFigures summary={s} only="second" />
      {s.provenance !== null && (
        <p className="provenance" style={{ margin: '4px 0 0' }}>
          Evidence: {provenanceText(s.provenance, s.sources)}
        </p>
      )}
      {s.historical !== null && (
        <p className="caption" style={{ margin: '4px 0 0' }}>
          Last sealed evidence (historical): coverage {label('coverage', s.historical.coverage ?? 'unknown')}
          {s.historical.aggregate !== undefined && <>, potential exposure {formatMoney(s.historical.aggregate)}</>}
        </p>
      )}
    </>
  )
}
