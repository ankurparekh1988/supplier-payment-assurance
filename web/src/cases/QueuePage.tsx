// The tenant's case queue: what the evidence covers, the labelled potential exposure, and
// the cases as the API ranks them. Search and filters map one to one to the API's query;
// pages move with the API's cursor, one page at a time.
import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient, type CaseQuery } from '../api/client'
import type { CaseSummary, TenantSummary } from '../api/contracts'
import { useAnnounce } from '../announce'
import { exposureNote, formatMoney, label, provenanceText, shortId } from '../format'
import { Loader } from '../Loader'
import { PageContainer, RECOVERY } from '../PageContainer'
import { caseHref } from '../routes'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Paper from '@mui/material/Paper'
import Stack from '@mui/material/Stack'
import Table from '@mui/material/Table'
import TableBody from '@mui/material/TableBody'
import TableCell from '@mui/material/TableCell'
import TableContainer from '@mui/material/TableContainer'
import TableHead from '@mui/material/TableHead'
import TablePagination from '@mui/material/TablePagination'
import TableRow from '@mui/material/TableRow'
import TextField from '@mui/material/TextField'
import Typography from '@mui/material/Typography'

type Props = { client: ApiClient; focus: boolean; limit: number | undefined }

type Filters = { status: string; family: string; severity: string; source: string; q: string }
const OPEN = ''
const NONE: Filters = { status: OPEN, family: '', severity: '', source: '', q: '' }
// The API's default page size, used when the route doesn't set one.
const PAGE_SIZE = 50
const SIZES = [25, 50, 100]

type Load =
  | { kind: 'loading' }
  | {
      kind: 'ready'
      items: CaseSummary[]
      next: string | null
      generation: number | null
      /** The cursor each page was read with; the first page has none. */
      cursors: (string | undefined)[]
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
    (cursor?: string): CaseQuery => ({
      status: filters.status === OPEN ? undefined : [filters.status],
      family: filters.family || undefined,
      severity: filters.severity || undefined,
      source: filters.source || undefined,
      q: filters.q || undefined,
      limit: size,
      cursor,
    }),
    [filters, size],
  )

  const first = useCallback(async () => {
    const mine = ++seq.current
    setLoad({ kind: 'loading' })
    try {
      const page = await client.cases(query())
      if (mine === seq.current)
        setLoad({
          kind: 'ready', items: page.items, next: page.next_cursor, generation: page.generation,
          cursors: [undefined], busy: false,
        })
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

  // Move to a neighbouring page: forward with the API's next cursor, back with the cursor
  // the earlier page was read with. Pages of different builds can't be mixed.
  const go = async (step: 1 | -1): Promise<void> => {
    if (load.kind !== 'ready' || load.busy) return
    const index = load.cursors.length - 1 + step
    if (index < 0 || (step === 1 && load.next === null)) return
    const cursor = step === 1 ? (load.next ?? undefined) : load.cursors[index]
    const mine = seq.current
    setLoad({ ...load, busy: true })
    try {
      const page = await client.cases(query(cursor))
      if (mine !== seq.current) return
      if (page.generation !== load.generation) {
        setNotice('The evidence was rebuilt; showing the queue from the start.')
        await first()
        return
      }
      const cursors = step === 1 ? [...load.cursors, cursor] : load.cursors.slice(0, index + 1)
      setLoad({ ...load, items: page.items, next: page.next_cursor, cursors, busy: false })
      announce(`Page ${index + 1} of cases`)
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

  const page = load.kind === 'ready' ? load.cursors.length - 1 : 0
  const shown = load.kind === 'ready' ? page * size + load.items.length : 0

  return (
    <>
      <PageContainer title="Duplicate recovery review" subtitle="Payments already made, found in published spending data." trail={RECOVERY} focus={focus} />
      <EvidenceBanner summary={summary} />
      <Stack direction={{ xs: 'column', md: 'row' }} spacing={2} sx={{ my: 2, alignItems: { md: 'flex-end' } }}>
        <Box
          component="form"
          role="search"
          onSubmit={(e: React.FormEvent) => {
            e.preventDefault()
            search(draft)
          }}
          sx={{ display: 'flex', gap: 1, flex: { md: '1 1 22rem' }, maxWidth: { md: '34rem' }, flexWrap: 'wrap', alignItems: 'flex-start' }}
        >
          <TextField
            type="search"
            size="small"
            placeholder="Case ID or supplier name"
            value={draft}
            onChange={(e) => setDraft(e.target.value)}
            slotProps={{ htmlInput: { 'aria-label': 'Search cases', maxLength: 100 } }}
            sx={{ flex: '1 1 14rem' }}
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
          sx={{ display: 'grid', gridTemplateColumns: { xs: '1fr 1fr', sm: 'repeat(4, minmax(8rem, 1fr))' }, gap: 1.5, flex: 1 }}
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
      </Stack>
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
        <Typography sx={{ my: 3 }}>{searching ? 'No cases match this search.' : 'No cases match these filters.'}</Typography>
      )}
      {load.kind === 'ready' && load.items.length > 0 && (
        <Paper variant="outlined">
          <TableContainer>
            <Table size="small" className="data cards" aria-busy={load.busy}>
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
                    <TableCell component="th" scope="row" data-label="Case ID">
                      <a href={caseHref(c.id)} aria-label={`Case ${c.id}`} className="mono">
                        {shortId(c.id)}
                      </a>
                    </TableCell>
                    <TableCell data-label="Supplier">{suppliersText(c.suppliers)}</TableCell>
                    <TableCell data-label="Data source">{provenanceText(c.provenance, c.sources)}</TableCell>
                    <TableCell data-label="Severity">{label('severity', c.severity)}</TableCell>
                    <TableCell data-label="Amount" align="right" className="num">
                      {formatMoney(c.amount)}
                    </TableCell>
                    <TableCell data-label="Payments" align="right" className="num">
                      {c.members}
                    </TableCell>
                    <TableCell data-label="Potential exposure" align="right" className="num">
                      {formatMoney(c.potential_exposure)}
                    </TableCell>
                    <TableCell data-label="Evidence">{evidenceText(c)}</TableCell>
                    <TableCell data-label="Status">{label('status', c.status)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          <nav aria-label="Case pages">
            <TablePagination
              component="div"
              page={page}
              rowsPerPage={size}
              rowsPerPageOptions={[...new Set([...SIZES, size])].sort((a, b) => a - b)}
              // The cursor can't count ahead; the total is exact once the last page is reached.
              count={load.next === null ? shown : -1}
              onPageChange={(_, next) => void go(next > page ? 1 : -1)}
              onRowsPerPageChange={(e) => {
                setNotice(null)
                setSize(Number(e.target.value))
              }}
              getItemAriaLabel={(type) => (type === 'next' ? 'Next page' : type === 'previous' ? 'Previous page' : `${type} page`)}
              slotProps={{
                select: { native: true, inputProps: { 'aria-label': 'Cases per page' } },
                actions: {
                  previousButton: { disabled: load.busy || page === 0 },
                  nextButton: { disabled: load.busy || load.next === null },
                },
              }}
              labelRowsPerPage="Per page"
            />
          </nav>
        </Paper>
      )}
    </>
  )
}

/** A labelled native select: real options on every device, sized to the form. */
function Choice({
  id, label: text, value, onChange, children,
}: {
  id: string
  label: string
  value: string
  onChange: (event: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => void
  children: React.ReactNode
}) {
  return (
    <TextField id={id} select size="small" label={text} value={value} onChange={onChange} slotProps={{ select: { native: true }, inputLabel: { shrink: true } }}>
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

const STATE_TEXT: Record<string, string> = {
  REBUILDING: 'Evidence is being rebuilt; figures return when it finishes.',
  STALE: 'Evidence is out of date: newer data arrived after the last build.',
  NONE: 'No case evidence yet.',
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
  const n = (k: string): number => s.counts[k] ?? 0
  const current = s.state === 'CURRENT'
  return (
    <>
      <Box sx={{ display: 'grid', gap: 2, gridTemplateColumns: { xs: '1fr', sm: '1fr 1fr', lg: 'repeat(4, 1fr)' } }}>
        <Metric
          title="Potential exposure"
          value={s.potential_exposure !== null ? formatMoney(s.potential_exposure) : '—'}
          caption={exposureNote(s.provenance)}
        />
        <Metric
          title="Cases to review"
          value={current ? String(n('REVIEW_REQUIRED')) : '—'}
          caption={
            current
              ? `${n('INCOMPLETE')} incomplete · ${n('CONFIRMED_BY_HUMAN')} confirmed · ${n('DISMISSED_BY_HUMAN')} dismissed`
              : 'Shown when evidence is current'
          }
        />
        <Metric
          title="Evidence coverage"
          value={s.coverage !== null ? `${s.covered_targets} of ${periods}` : '—'}
          caption={s.coverage !== null ? `Months covered · coverage ${label('coverage', s.coverage)}` : 'Shown when evidence is current'}
        />
        <Metric title="Evidence currency" value={label('state', s.state)} caption={STATE_TEXT[s.state] ?? 'From the latest evidence build'} />
      </Box>
      <p className="caption" style={{ margin: '12px 0 0' }}>
        {s.label}
      </p>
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
