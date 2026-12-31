// The organisation's anomaly cases: single payments a frozen rule flagged, highest severity
// and amount first. Rows a rule could not evaluate are counted by reason above the list;
// they are never shown as clear.
import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { AnomalyCase, AnomalyStatus, TenantSummary } from '../api/contracts'
import { useAnnounce } from '../announce'
import { formatDate, formatMoney, label, shortId } from '../format'
import { FilterToolbar, GROUP } from '../forms/FilterToolbar'
import { Loader } from '../Loader'
import { PageContainer, RECOVERY } from '../PageContainer'
import { anomalyCaseHref } from '../routes'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Paper from '@mui/material/Paper'
import Table from '@mui/material/Table'
import TableBody from '@mui/material/TableBody'
import TableCell from '@mui/material/TableCell'
import TableContainer from '@mui/material/TableContainer'
import TableHead from '@mui/material/TableHead'
import TableRow from '@mui/material/TableRow'
import Typography from '@mui/material/Typography'
import { exposureText, gapRows, KINDS, kindLabel, statusLabel } from './anomaly'
import { Choice } from './QueuePage'
import { RecoverySwitch, SeparateFigures } from './RecoveryHeader'

type Props = { client: ApiClient; focus: boolean }

const PAGE_SIZE = 50
const STATUSES: AnomalyStatus[] = ['REVIEW_REQUIRED', 'CONFIRMED_BY_HUMAN', 'DISMISSED_BY_HUMAN', 'SUPERSEDED']

type Filters = { status: AnomalyStatus; kind: string; severity: string }
type Load =
  | { kind: 'loading' }
  | { kind: 'ready'; items: AnomalyCase[]; next: string | null; gaps: Record<string, number>; busy: boolean }
  | { kind: 'error'; code: string }

/** Plain words for a refusal or failure the anomaly list can't recover from by itself. */
export function anomalyError(code: string): string {
  if (code === 'forbidden') return "Your role can't view anomaly cases."
  if (code === 'not_found') return 'Anomaly cases aren’t available for your organisation.'
  return "The anomaly cases couldn't be loaded."
}

export function AnomalyQueuePage({ client, focus }: Props) {
  const [filters, setFilters] = useState<Filters>({ status: 'REVIEW_REQUIRED', kind: '', severity: '' })
  const [load, setLoad] = useState<Load>({ kind: 'loading' })
  const [summary, setSummary] = useState<TenantSummary | null>(null)
  const announce = useAnnounce()
  const seq = useRef(0)

  const fetchPage = useCallback(
    (cursor?: string) =>
      client.anomalyCases({
        status: [filters.status],
        kind: filters.kind || undefined,
        severity: filters.severity || undefined,
        limit: PAGE_SIZE,
        cursor,
      }),
    [client, filters],
  )

  const first = useCallback(async () => {
    const mine = ++seq.current
    setLoad({ kind: 'loading' })
    try {
      const page = await fetchPage()
      if (mine === seq.current) setLoad({ kind: 'ready', items: page.items, next: page.next_cursor, gaps: page.gaps, busy: false })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }, [fetchPage])

  useEffect(() => {
    void first()
  }, [first])

  useEffect(() => {
    let live = true
    client.summary().then(
      (s) => live && setSummary(s),
      () => {},
    )
    return () => {
      live = false
    }
  }, [client])

  const more = async (): Promise<void> => {
    if (load.kind !== 'ready' || load.busy || load.next === null) return
    const mine = seq.current
    setLoad({ ...load, busy: true })
    try {
      const page = await fetchPage(load.next)
      if (mine !== seq.current) return
      setLoad({ ...load, items: [...load.items, ...page.items], next: page.next_cursor, busy: false })
      announce(`${page.items.length} more anomaly cases`)
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }

  const change = (key: keyof Filters) => (e: React.ChangeEvent<HTMLInputElement | HTMLTextAreaElement>) => setFilters((f) => ({ ...f, [key]: e.target.value }))

  return (
    <>
      <PageContainer title="Payment anomaly review" subtitle="Single payments a fixed rule flagged for review. A flag is for review, not a finding." trail={RECOVERY} focus={focus} />
      <RecoverySwitch current="anomalies" />
      {summary !== null && <SeparateFigures summary={summary} />}
      {load.kind === 'ready' && <NotEvaluated gaps={load.gaps} />}
      <FilterToolbar label="Find anomaly cases">
        <Box component="form" aria-label="Filter anomaly cases" onSubmit={(e: React.FormEvent) => e.preventDefault()} sx={GROUP}>
          <Choice id="anomaly-status" label="Status" value={filters.status} onChange={change('status')}>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {statusLabel(s)}
              </option>
            ))}
          </Choice>
          <Choice id="anomaly-kind" label="Rule" value={filters.kind} onChange={change('kind')}>
            <option value="">Any rule</option>
            {KINDS.map((k) => (
              <option key={k} value={k}>
                {kindLabel(k)}
              </option>
            ))}
          </Choice>
          <Choice id="anomaly-severity" label="Severity" value={filters.severity} onChange={change('severity')}>
            <option value="">Any severity</option>
            {['HIGH', 'MEDIUM', 'LOW'].map((s) => (
              <option key={s} value={s}>
                {label('severity', s)}
              </option>
            ))}
          </Choice>
        </Box>
      </FilterToolbar>
      {load.kind === 'loading' && <Loader label="Loading anomaly cases" />}
      {load.kind === 'error' && (
        <p className="problem">
          {anomalyError(load.code)}{' '}
          {load.code !== 'forbidden' && (
            <Button variant="outlined" size="small" onClick={() => void first()}>
              Try again
            </Button>
          )}
        </p>
      )}
      {load.kind === 'ready' && load.items.length === 0 && <Typography sx={{ my: 3 }}>No anomaly cases match these filters.</Typography>}
      {load.kind === 'ready' && load.items.length > 0 && (
        <Paper variant="outlined">
          <TableContainer>
            <Table size="small" className="data" aria-busy={load.busy}>
              <caption className="visually-hidden">Anomaly cases, highest severity and amount first</caption>
              <TableHead>
                <TableRow>
                  <TableCell scope="col">Case ID</TableCell>
                  <TableCell scope="col">Supplier</TableCell>
                  <TableCell scope="col">Rules</TableCell>
                  <TableCell scope="col">Severity</TableCell>
                  <TableCell scope="col" align="right">Amount</TableCell>
                  <TableCell scope="col">Exposure</TableCell>
                  <TableCell scope="col">Paid</TableCell>
                  <TableCell scope="col">Evidence</TableCell>
                  <TableCell scope="col">Status</TableCell>
                </TableRow>
              </TableHead>
              <TableBody>
                {load.items.map((c) => (
                  <TableRow key={c.id} hover>
                    <TableCell component="th" scope="row">
                      <a href={anomalyCaseHref(c.id)} aria-label={`Anomaly case ${c.id}`} className="mono">
                        {shortId(c.id)}
                      </a>
                    </TableCell>
                    <TableCell>{c.supplier ?? 'Not named in the data'}</TableCell>
                    <TableCell>{c.kinds.map(kindLabel).join(', ')}</TableCell>
                    <TableCell>{label('severity', c.severity)}</TableCell>
                    <TableCell align="right" className="num">
                      {formatMoney(c.amount)}
                    </TableCell>
                    <TableCell>{exposureText(c)}</TableCell>
                    <TableCell>
                      {formatDate(c.payment_date)} · {c.source_name}
                    </TableCell>
                    <TableCell>{c.evidence_current ? 'Current' : 'Changed: awaiting a re-run'}</TableCell>
                    <TableCell>{statusLabel(c.status)}</TableCell>
                  </TableRow>
                ))}
              </TableBody>
            </Table>
          </TableContainer>
          {load.next !== null && (
            <Box sx={{ p: 1.5, borderTop: 1, borderColor: 'divider' }}>
              <Button variant="outlined" size="small" disabled={load.busy} onClick={() => void more()}>
                Show more cases
              </Button>
            </Box>
          )}
        </Paper>
      )}
    </>
  )
}

/** Rows each rule could not evaluate, by reason; these are not clear results. */
function NotEvaluated({ gaps }: { gaps: Record<string, number> }) {
  const rows = gapRows(gaps)
  return (
    <Box component="section" aria-labelledby="not-evaluated" sx={{ mt: 2 }}>
      <Typography id="not-evaluated" component="h2" variant="h3">
        Not evaluated
      </Typography>
      {rows.length === 0 ? (
        <p className="caption">Every rule evaluated every payment it applies to in the latest runs.</p>
      ) : (
        <>
          <p className="caption" style={{ margin: '4px 0 8px' }}>
            Payments a rule could not check, from each month&apos;s latest run. They are not clear results.
          </p>
          <Table size="small" className="data">
            <caption className="visually-hidden">Payments not evaluated, by rule and reason</caption>
            <TableHead>
              <TableRow>
                <TableCell scope="col">Rule</TableCell>
                <TableCell scope="col">Reason</TableCell>
                <TableCell scope="col" align="right">Payments</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {rows.map((r) => (
                <TableRow key={`${r.rule}-${r.reason}`}>
                  <TableCell component="th" scope="row">{r.rule}</TableCell>
                  <TableCell>{r.reason}</TableCell>
                  <TableCell align="right" className="num">{r.count}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </>
      )}
    </Box>
  )
}
