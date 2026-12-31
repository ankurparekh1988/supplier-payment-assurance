// The organisation's screening cases: supplier, officer and PSC names that matched the UK
// Sanctions List, for a compliance reviewer to confirm or dismiss. Strong and possible
// matches are listed apart; the server ranks them and counts the filter.
import { useCallback, useEffect, useRef, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { ScreeningCase, ScreeningStatus } from '../api/contracts'
import { useAnnounce } from '../announce'
import { formatMoment, label, shortId } from '../format'
import { FilterToolbar, GROUP } from '../forms/FilterToolbar'
import { Loader } from '../Loader'
import { COMPLIANCE, PageContainer } from '../PageContainer'
import { screeningCaseHref } from '../routes'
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
import { Choice, Pager } from './QueuePage'

type Props = { client: ApiClient; focus: boolean }

const PAGE_SIZE = 20
const STATUSES: ScreeningStatus[] = ['OPEN', 'CONFIRMED', 'FALSE_POSITIVE']

type Load =
  | { kind: 'loading' }
  | { kind: 'ready'; items: ScreeningCase[]; total: number; page: number; busy: boolean }
  | { kind: 'error'; code: string }

/** Plain words for a refusal or failure the screening list can't recover from by itself. */
export function screeningError(code: string): string {
  if (code === 'forbidden') return "Your role can't view screening cases."
  if (code === 'not_found') return 'Supplier screening isn’t available for your organisation.'
  return "The screening cases couldn't be loaded."
}

/** Who matched: the supplier itself, or one of its officers or PSCs, by name. */
export function subjectText(c: Pick<ScreeningCase, 'subject_kind' | 'subject_form'>): string {
  return c.subject_kind === 'SUPPLIER' ? c.subject_form : `${label('subject', c.subject_kind)}: ${c.subject_form}`
}

export function ScreeningQueuePage({ client, focus }: Props) {
  const [status, setStatus] = useState<ScreeningStatus>('OPEN')
  const [size, setSize] = useState(PAGE_SIZE)
  const [load, setLoad] = useState<Load>({ kind: 'loading' })
  const announce = useAnnounce()
  const seq = useRef(0)

  const fetchPage = useCallback(
    (page: number) => client.screeningCases({ status: [status], limit: size, offset: page * size }),
    [client, status, size],
  )

  const first = useCallback(async () => {
    const mine = ++seq.current
    setLoad({ kind: 'loading' })
    try {
      const page = await fetchPage(0)
      if (mine === seq.current) setLoad({ kind: 'ready', items: page.items, total: page.total, page: 0, busy: false })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }, [fetchPage])

  useEffect(() => {
    void first()
  }, [first])

  const goTo = async (target: number): Promise<void> => {
    if (load.kind !== 'ready' || load.busy || target === load.page) return
    const mine = seq.current
    setLoad({ ...load, busy: true })
    try {
      const page = await fetchPage(target)
      if (mine !== seq.current) return
      setLoad({ kind: 'ready', items: page.items, total: page.total, page: target, busy: false })
      announce(`Page ${target + 1} of screening cases`)
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (mine === seq.current && code !== 'stale') setLoad({ kind: 'error', code })
    }
  }

  const strong = load.kind === 'ready' ? load.items.filter((c) => c.result === 'STRONG') : []
  const possible = load.kind === 'ready' ? load.items.filter((c) => c.result === 'POSSIBLE') : []

  return (
    <>
      <PageContainer
        title="Supplier screening"
        subtitle="Supplier, officer and PSC names that matched the UK Sanctions List. A match is for review, not a finding."
        trail={COMPLIANCE}
        focus={focus}
      />
      <FilterToolbar label="Find screening cases">
        <Box component="form" aria-label="Filter screening cases" onSubmit={(e: React.FormEvent) => e.preventDefault()} sx={GROUP}>
          <Choice id="screening-status" label="Status" value={status} onChange={(e) => setStatus(e.target.value as ScreeningStatus)}>
            {STATUSES.map((s) => (
              <option key={s} value={s}>
                {label('screeningStatus', s)}
              </option>
            ))}
          </Choice>
        </Box>
      </FilterToolbar>
      {load.kind === 'loading' && <Loader label="Loading screening cases" />}
      {load.kind === 'error' && (
        <p className="problem">
          {screeningError(load.code)}{' '}
          {load.code !== 'forbidden' && (
            <Button variant="outlined" size="small" onClick={() => void first()}>
              Try again
            </Button>
          )}
        </p>
      )}
      {load.kind === 'ready' && load.items.length === 0 && (
        <Typography sx={{ my: 3 }}>
          {status === 'OPEN' ? 'No screening cases are open for review.' : `No ${label('screeningStatus', status).toLowerCase()} cases.`}
        </Typography>
      )}
      {load.kind === 'ready' && load.items.length > 0 && (
        <Paper variant="outlined">
          <p className="caption" style={{ margin: 0, padding: '12px 16px 0' }}>
            {load.total} {load.total === 1 ? 'case' : 'cases'} · strong matches first
          </p>
          {strong.length > 0 && <Matches title="Strong matches" note="Name and an identifier agree." items={strong} busy={load.busy} />}
          {possible.length > 0 && <Matches title="Possible matches" note="Name only; no identifier agrees." items={possible} busy={load.busy} />}
          {load.total > size && (
            <Pager
              page={load.page}
              size={size}
              total={load.total}
              shown={load.items.length}
              busy={load.busy}
              onPage={(target) => void goTo(target)}
              onSize={setSize}
            />
          )}
        </Paper>
      )}
    </>
  )
}

function Matches({ title, note, items, busy }: { title: string; note: string; items: ScreeningCase[]; busy: boolean }) {
  const id = `matches-${title.split(' ')[0].toLowerCase()}`
  return (
    <Box component="section" aria-labelledby={id} sx={{ pt: 2 }}>
      <Typography id={id} component="h2" variant="h3" sx={{ px: 2, mb: 0.5 }}>
        {title} ({items.length})
      </Typography>
      <p className="caption" style={{ margin: '0 16px 8px' }}>
        {note}
      </p>
      <TableContainer>
        <Table size="small" className="data" aria-busy={busy}>
          <caption className="visually-hidden">{title}, highest score first</caption>
          <TableHead>
            <TableRow>
              <TableCell scope="col">Case ID</TableCell>
              <TableCell scope="col">Supplier</TableCell>
              <TableCell scope="col">Matched name</TableCell>
              <TableCell scope="col">List entry</TableCell>
              <TableCell scope="col">Result</TableCell>
              <TableCell scope="col" align="right">Score</TableCell>
              <TableCell scope="col">Opened</TableCell>
              <TableCell scope="col">Status</TableCell>
            </TableRow>
          </TableHead>
          <TableBody>
            {items.map((c) => (
              <TableRow key={c.id} hover>
                <TableCell component="th" scope="row">
                  <a href={screeningCaseHref(c.id)} aria-label={`Screening case ${c.id}`} className="mono">
                    {shortId(c.id)}
                  </a>
                </TableCell>
                <TableCell>{c.supplier ?? 'Not named in the data'}</TableCell>
                <TableCell>{subjectText(c)}</TableCell>
                <TableCell>
                  {c.unique_id} · {label('entryKind', c.entry_kind)}
                </TableCell>
                <TableCell>{label('hitResult', c.result)}</TableCell>
                <TableCell align="right" className="num">
                  {c.score}
                </TableCell>
                <TableCell>{formatMoment(c.opened_at)}</TableCell>
                <TableCell>{label('screeningStatus', c.status)}</TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      </TableContainer>
    </Box>
  )
}
