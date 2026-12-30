// One screening case: the facts across the full width, then the evidence tabs (the
// compliance evidence for the head hit, the hit history and the decisions) beside the
// decision, as on a duplicate case. What agreed, what was paid and what is still
// unscreened are shown as the server reported them; nothing is inferred here.
import { type ReactNode, useCallback, useEffect, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { Me, ScreeningDetail, ScreeningHit } from '../api/contracts'
import { formatDate, formatMoment, formatMoney, label, shortId } from '../format'
import { Loader } from '../Loader'
import { PageContainer, SCREENING } from '../PageContainer'
import type { CaseView } from './CasePage'
import { screeningError, subjectText } from './ScreeningQueuePage'
import { Tabs } from './Tabs'
import Alert from '@mui/material/Alert'
import Box from '@mui/material/Box'
import Button from '@mui/material/Button'
import Paper from '@mui/material/Paper'
import Snackbar from '@mui/material/Snackbar'
import Table from '@mui/material/Table'
import TableBody from '@mui/material/TableBody'
import TableCell from '@mui/material/TableCell'
import TableHead from '@mui/material/TableHead'
import TableRow from '@mui/material/TableRow'
import Typography from '@mui/material/Typography'

export type ScreeningCaseView = Omit<CaseView, 'detail'> & { detail: ScreeningDetail }

type Props = {
  client: ApiClient
  id: string
  me: Me
  focus: boolean
  decision: (view: ScreeningCaseView) => ReactNode
}

type Toast = { message: string; tone: 'success' | 'warning' | 'error' }

/** Why this person can't decide this screening case now, or null when the form may show. */
export function screeningNotDecidable(me: Me, detail: ScreeningDetail): string | null {
  if (!me.permissions.includes('screening.decide')) return 'Your role can read this case but not record a decision.'
  if (detail.case.status !== 'OPEN') return 'This case is decided. A changed match reopens it.'
  return null
}

/** Payments to the supplier while it matched, or why that can't be said. */
export function paidText(detail: ScreeningDetail): string {
  const paid = detail.paid_while_matched
  if (paid === null) return 'Undated: payments after designation unknown.'
  const since = formatDate(paid.since)
  if (paid.payments === 0) return `No current payments on or after ${since}.`
  return `${paid.payments} ${paid.payments === 1 ? 'payment' : 'payments'} totalling ${formatMoney(paid.total)} on or after ${since}.`
}

/** What agreed besides the name, in words. */
export function agreedText(hit: Pick<ScreeningHit, 'agreed'>): string {
  if (hit.agreed.length === 0) return 'Name only: no identifier agrees.'
  return hit.agreed.map((a) => `${label('agreed', a.kind)} ${a.value}`).join(', ')
}

/** The subject's standing at the company, for an officer or PSC. */
function standing(hit: ScreeningHit): string | null {
  if (hit.subject_kind === 'SUPPLIER') return null
  const parts = [hit.relationship?.replaceAll('-', ' ') ?? 'role not given']
  if (hit.control_band.length > 0) parts.push(hit.control_band.map((b) => b.replaceAll('-', ' ')).join('; '))
  if (hit.source_date !== null) parts.push(`${hit.subject_kind === 'PSC' ? 'notified' : 'appointed'} ${formatDate(hit.source_date)}`)
  return parts.join(' · ')
}

function HitFacts({ hit }: { hit: ScreeningHit }) {
  const role = standing(hit)
  return (
    <dl className="facts">
      <div className="wide">
        <dt>Subject</dt>
        <dd>
          {label('subject', hit.subject_kind)}: {hit.subject_form}
        </dd>
      </div>
      <div className="wide">
        <dt>Listed name</dt>
        <dd>{hit.matched_form}</dd>
      </div>
      <div>
        <dt>Result</dt>
        <dd>{label('hitResult', hit.result)}</dd>
      </div>
      <div>
        <dt>Name score</dt>
        <dd className="num">{hit.score}</dd>
      </div>
      <div className="wide">
        <dt>Agrees</dt>
        <dd>{agreedText(hit)}</dd>
      </div>
      {role !== null && (
        <div className="wide">
          <dt>Standing</dt>
          <dd>{role}</dd>
        </div>
      )}
      <div>
        <dt>Entry</dt>
        <dd>{label('entryKind', hit.entry_kind)}</dd>
      </div>
      <div className="wide">
        <dt>Regime</dt>
        <dd>{hit.regime}</dd>
      </div>
      <div>
        <dt>Designated</dt>
        <dd>{hit.designated_on === null ? 'Not published' : formatDate(hit.designated_on)}</dd>
      </div>
      <div>
        <dt>List snapshot</dt>
        <dd>
          {formatDate(hit.list_generated_on)} (load {hit.load_sequence})
        </dd>
      </div>
      <div>
        <dt>Screened</dt>
        <dd>{formatMoment(hit.screened_at)}</dd>
      </div>
    </dl>
  )
}

function Compliance({ detail }: { detail: ScreeningDetail }) {
  return (
    <>
      <Typography component="h3" variant="h3" sx={{ mt: 2 }}>
        Evidence for this version
      </Typography>
      <HitFacts hit={detail.head} />
      <Typography component="h3" variant="h3" sx={{ mt: 2 }}>
        Paid while matched
      </Typography>
      <p>{paidText(detail)}</p>
      <p className="caption">Payments before the designation date are not counted, and a later list says nothing about earlier dates.</p>
      <Typography component="h3" variant="h3" sx={{ mt: 2 }}>
        The supplier&apos;s latest screening
      </Typography>
      {detail.checks.length === 0 ? (
        <p>No screening result recorded.</p>
      ) : (
        <>
          <p>Result: {detail.supplier_result === null ? 'none recorded' : label('screenResult', detail.supplier_result)}</p>
          <Table size="small" className="data">
            <caption className="visually-hidden">Checks in the supplier&apos;s latest screening</caption>
            <TableHead>
              <TableRow>
                <TableCell scope="col">Check</TableCell>
                <TableCell scope="col">State</TableCell>
                <TableCell scope="col">Why not screened</TableCell>
              </TableRow>
            </TableHead>
            <TableBody>
              {detail.checks.map((c) => (
                <TableRow key={c.check}>
                  <TableCell component="th" scope="row">{label('check', c.check)}</TableCell>
                  <TableCell>{label('checkState', c.state)}</TableCell>
                  <TableCell>{c.reason === null ? '' : label('checkReason', c.reason)}</TableCell>
                </TableRow>
              ))}
            </TableBody>
          </Table>
        </>
      )}
    </>
  )
}

function Hits({ detail }: { detail: ScreeningDetail }) {
  return (
    <>
      <Table size="small" className="data">
        <caption className="visually-hidden">Hits for this case, the current one first</caption>
        <TableHead>
          <TableRow>
            <TableCell scope="col">Screened</TableCell>
            <TableCell scope="col">Result</TableCell>
            <TableCell scope="col" align="right">Score</TableCell>
            <TableCell scope="col">Agrees</TableCell>
            <TableCell scope="col">List snapshot</TableCell>
            <TableCell scope="col">Current</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {detail.hits.map((h) => (
            <TableRow key={h.id}>
              <TableCell component="th" scope="row">{formatMoment(h.screened_at)}</TableCell>
              <TableCell>{label('hitResult', h.result)}</TableCell>
              <TableCell align="right" className="num">{h.score}</TableCell>
              <TableCell>{agreedText(h)}</TableCell>
              <TableCell>
                {formatDate(h.list_generated_on)} (load {h.load_sequence})
              </TableCell>
              <TableCell>{h.id === detail.head.id ? 'Yes' : 'No'}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {detail.hits_total > detail.hits.length && (
        <p className="caption">
          Showing the latest {detail.hits.length} of {detail.hits_total} hits.
        </p>
      )}
    </>
  )
}

function Decisions({ detail }: { detail: ScreeningDetail }) {
  if (detail.decisions.length === 0) return <p>No decisions yet.</p>
  return (
    <>
      <Table size="small" className="data">
        <caption className="visually-hidden">Decision history, newest first</caption>
        <TableHead>
          <TableRow>
            <TableCell scope="col">Decided</TableCell>
            <TableCell scope="col">Decision</TableCell>
            <TableCell scope="col">Comment</TableCell>
            <TableCell scope="col">Role</TableCell>
            <TableCell scope="col" align="right">On version</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {detail.decisions.map((d) => (
            <TableRow key={d.id}>
              <TableCell component="th" scope="row">{formatMoment(d.decided_at)}</TableCell>
              <TableCell>{label('screeningDecision', d.decision)}</TableCell>
              <TableCell sx={{ whiteSpace: 'pre-wrap' }}>{d.comment}</TableCell>
              <TableCell>{label('role', d.actor_role)}</TableCell>
              <TableCell align="right" className="num">{d.case_version}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
      {detail.decisions_total > detail.decisions.length && (
        <p className="caption">
          Showing the latest {detail.decisions.length} of {detail.decisions_total} decisions.
        </p>
      )}
    </>
  )
}

export function ScreeningCasePage({ client, id, me, focus, decision }: Props) {
  const [state, setState] = useState<{ kind: 'loading' } | { kind: 'ready'; detail: ScreeningDetail } | { kind: 'error'; code: string }>({ kind: 'loading' })
  const [toast, setToast] = useState<Toast | null>(null)
  const [tab, setTab] = useState('compliance')

  const reload = useCallback(async () => {
    try {
      setState({ kind: 'ready', detail: await client.screeningDetail(id) })
    } catch (error) {
      const code = error instanceof ApiError ? error.code : 'unexpected'
      if (code !== 'stale') setState({ kind: 'error', code })
    }
  }, [client, id])

  useEffect(() => {
    void reload()
  }, [reload])

  const settle = (message: string, tone: 'success' | 'warning'): void => {
    setToast({ message, tone })
    void reload()
  }
  const notify = (message: string, tone: 'warning' | 'error'): void => setToast({ message, tone })

  if (state.kind === 'loading')
    return (
      <PageContainer title={`Screening case ${shortId(id)}`} trail={SCREENING} focus={focus}>
        <Loader label="Loading the case" />
      </PageContainer>
    )
  if (state.kind === 'error')
    return (
      <PageContainer title={state.code === 'not_found' ? 'Case not found' : 'Case unavailable'} trail={SCREENING} focus={focus}>
        {state.code !== 'not_found' && (
          <p className="problem">
            {state.code === 'forbidden' ? screeningError('forbidden') : "The case couldn't be loaded."}{' '}
            {state.code !== 'forbidden' && (
              <Button variant="outlined" size="small" onClick={() => void reload()}>
                Try again
              </Button>
            )}
          </p>
        )}
      </PageContainer>
    )

  const { detail } = state
  const c = detail.case
  const reason = screeningNotDecidable(me, detail)
  return (
    <>
      <PageContainer title={`Screening case ${shortId(c.id)}`} trail={SCREENING} focus={focus} />
      <Paper component="section" variant="outlined" aria-label="Case facts" className="facts summary" sx={{ p: 2 }}>
        <dl>
          <div className="wide">
            <dt>Supplier</dt>
            <dd>{c.supplier ?? 'Not named in the data'}</dd>
          </div>
          <div className="wide">
            <dt>Case ID</dt>
            <dd className="mono">{c.id}</dd>
          </div>
          <div className="wide">
            <dt>Matched name</dt>
            <dd>{subjectText(c)}</dd>
          </div>
          <div>
            <dt>List entry</dt>
            <dd>{c.unique_id}</dd>
          </div>
          <div>
            <dt>Result</dt>
            <dd>{label('hitResult', c.result)}</dd>
          </div>
          <div>
            <dt>Status</dt>
            <dd>{label('screeningStatus', c.status)}</dd>
          </div>
          <div>
            <dt>Opened</dt>
            <dd>{formatMoment(c.opened_at)}</dd>
          </div>
          <div>
            <dt>Version</dt>
            <dd>{c.version}</dd>
          </div>
        </dl>
      </Paper>
      <Box sx={{ display: 'grid', gridTemplateColumns: { xs: 'minmax(0, 1fr)', lg: 'minmax(0, 7fr) minmax(18rem, 3fr)' }, gap: 2, alignItems: 'start', mt: 2 }}>
        <Paper component="section" variant="outlined" aria-label="Case evidence" sx={{ px: 2, pb: 1, minWidth: 0 }}>
          <Tabs
            label="Case evidence"
            selected={tab}
            onSelect={setTab}
            tabs={[
              { id: 'compliance', label: 'Compliance', panel: () => <Compliance detail={detail} /> },
              { id: 'hits', label: `Hit history (${detail.hits_total})`, panel: () => <Hits detail={detail} /> },
              { id: 'decisions', label: `Decisions (${detail.decisions_total})`, panel: () => <Decisions detail={detail} /> },
            ]}
          />
        </Paper>
        <Paper component="section" variant="outlined" className="decision" aria-labelledby="decision-heading" sx={{ p: 2 }}>
          <Typography id="decision-heading" component="h2" variant="h2" sx={{ mt: 0, mb: 1 }}>
            Decision
          </Typography>
          {reason !== null ? <p>{reason}</p> : decision({ detail, settle, notify })}
        </Paper>
      </Box>
      <Snackbar
        key={toast?.message}
        open={toast !== null}
        autoHideDuration={toast?.tone === 'success' ? 6000 : null}
        onClose={(_, why) => why !== 'clickaway' && setToast(null)}
        anchorOrigin={{ vertical: 'top', horizontal: 'right' }}
        sx={{ top: { sm: 80 }, maxWidth: 480 }}
      >
        <Alert severity={toast?.tone ?? 'success'} variant="filled" onClose={() => setToast(null)}>
          {toast?.message}
        </Alert>
      </Snackbar>
    </>
  )
}
