// One anomaly case: the payment's facts across the full width, then the evidence tabs (each
// rule's outcome with the history it used, and the decisions) beside the decision. A rule
// that could not be evaluated says why; it never reads as clear.
import { type ReactNode, useCallback, useEffect, useState } from 'react'
import { ApiError, type ApiClient } from '../api/client'
import type { AnomalyDetail, Me } from '../api/contracts'
import { formatDate, formatMoment, formatMoney, formatMonth, label, shortId } from '../format'
import { Loader } from '../Loader'
import { ANOMALIES, PageContainer } from '../PageContainer'
import { anomalyError } from './anomaly'
import { anomalyNotDecidable, cardLabel, decisionLabel, exposureText, historyRows, kindsText, ruleRows, statusLabel } from './anomaly'
import type { CaseView } from './CasePage'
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

export type AnomalyCaseView = Omit<CaseView, 'detail'> & { detail: AnomalyDetail }

type Props = {
  client: ApiClient
  id: string
  me: Me
  focus: boolean
  decision: (view: AnomalyCaseView) => ReactNode
}

type Toast = { message: string; tone: 'success' | 'warning' | 'error' }

const REVERSAL: Record<string, string> = {
  NONE: 'No credit found',
  MATCHED: 'Cancelled by a matching credit',
  CONTESTED: 'Credit unresolved: contested',
  AMBIGUOUS_CREDIT: 'Credit unresolved: more than one candidate',
  INCOMPLETE: 'Credit unresolved: coverage incomplete',
}

function Rules({ detail }: { detail: AnomalyDetail }) {
  if (detail.rules.length === 0) {
    return detail.case.status === 'SUPERSEDED' ? (
      <p>No rule flags this payment on current evidence. The rules that flagged it before no longer apply.</p>
    ) : (
      <p>No rule outcomes in the current run.</p>
    )
  }
  return (
    <>
      <RuleTable detail={detail} />
      <History detail={detail} />
    </>
  )
}

function History({ detail }: { detail: AnomalyDetail }) {
  const asOf = detail.rules.find((r) => r.kind === 'UNUSUAL_AMOUNT')?.evidence.as_of
  if (detail.history.length === 0) return null
  return (
    <Box component="section" aria-labelledby="history-used" sx={{ mt: 2 }}>
      <Typography id="history-used" component="h2" variant="h3">
        Earlier payments used
      </Typography>
      <p className="caption" style={{ margin: '4px 0 8px' }}>
        The same-supplier payments both history rules read{asOf ? `, as published by ${formatMonth(`${asOf}-01`)}` : ''}.
      </p>
      <Table size="small" className="data">
        <caption className="visually-hidden">Earlier payments the history rules used, oldest first</caption>
        <TableHead>
          <TableRow>
            <TableCell scope="col">Paid</TableCell>
            <TableCell scope="col" align="right">Amount</TableCell>
            <TableCell scope="col">Procurement card</TableCell>
          </TableRow>
        </TableHead>
        <TableBody>
          {historyRows(detail.history).map((h) => (
            <TableRow key={h.id}>
              <TableCell component="th" scope="row">{h.date}</TableCell>
              <TableCell align="right" className="num">{h.amount}</TableCell>
              <TableCell>{h.card}</TableCell>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Box>
  )
}

function RuleTable({ detail }: { detail: AnomalyDetail }) {
  return (
    <Table size="small" className="data">
      <caption className="visually-hidden">Each rule&apos;s outcome for this payment in the current run</caption>
      <TableHead>
        <TableRow>
          <TableCell scope="col">Rule</TableCell>
          <TableCell scope="col">Result</TableCell>
          <TableCell scope="col">Evidence</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {ruleRows(detail.rules).map((r) => (
          <TableRow key={r.kind}>
            <TableCell component="th" scope="row">{r.rule}</TableCell>
            <TableCell>{r.result}</TableCell>
            <TableCell>
              {r.evidence.length === 0 ? (
                '—'
              ) : (
                <dl className="facts">
                  {r.evidence.map(([k, v]) => (
                    <div key={k}>
                      <dt>{k}</dt>
                      <dd>{v}</dd>
                    </div>
                  ))}
                </dl>
              )}
            </TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

function Decisions({ detail }: { detail: AnomalyDetail }) {
  if (detail.decisions.length === 0) return <p>No decisions yet.</p>
  return (
    <Table size="small" className="data">
      <caption className="visually-hidden">Decision history, newest first</caption>
      <TableHead>
        <TableRow>
          <TableCell scope="col">Decided</TableCell>
          <TableCell scope="col">Decision</TableCell>
          <TableCell scope="col">Role</TableCell>
          <TableCell scope="col" align="right">On version</TableCell>
        </TableRow>
      </TableHead>
      <TableBody>
        {detail.decisions.map((d) => (
          <TableRow key={d.id}>
            <TableCell component="th" scope="row">{formatMoment(d.decided_at)}</TableCell>
            <TableCell>{decisionLabel(d.decision)}</TableCell>
            <TableCell>{label('role', d.actor_role)}</TableCell>
            <TableCell align="right" className="num">{d.case_version}</TableCell>
          </TableRow>
        ))}
      </TableBody>
    </Table>
  )
}

export function AnomalyCasePage({ client, id, me, focus, decision }: Props) {
  const [state, setState] = useState<{ kind: 'loading' } | { kind: 'ready'; detail: AnomalyDetail } | { kind: 'error'; code: string }>({ kind: 'loading' })
  const [toast, setToast] = useState<Toast | null>(null)
  const [tab, setTab] = useState('rules')

  const reload = useCallback(async () => {
    try {
      setState({ kind: 'ready', detail: await client.anomalyDetail(id) })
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
      <PageContainer title={`Anomaly case ${shortId(id)}`} trail={ANOMALIES} focus={focus}>
        <Loader label="Loading the case" />
      </PageContainer>
    )
  if (state.kind === 'error')
    return (
      <PageContainer title={state.code === 'not_found' ? 'Case not found' : 'Case unavailable'} trail={ANOMALIES} focus={focus}>
        {state.code !== 'not_found' && (
          <p className="problem">
            {state.code === 'forbidden' ? anomalyError('forbidden') : "The case couldn't be loaded."}{' '}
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
  const reason = anomalyNotDecidable(me, detail)
  return (
    <>
      <PageContainer title={`Anomaly case ${shortId(c.id)}`} trail={ANOMALIES} focus={focus} />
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
            <dt>Flagged by</dt>
            <dd>{kindsText(c)}</dd>
          </div>
          <div>
            <dt>Amount</dt>
            <dd className="num">{formatMoney(c.amount)}</dd>
          </div>
          <div>
            <dt>Exposure</dt>
            <dd>{exposureText(c)}</dd>
          </div>
          <div>
            <dt>Severity</dt>
            <dd>{label('severity', c.severity)}</dd>
          </div>
          <div>
            <dt>Status</dt>
            <dd>{statusLabel(c.status)}</dd>
          </div>
          <div>
            <dt>Paid</dt>
            <dd>{formatDate(c.payment_date)}</dd>
          </div>
          <div>
            <dt>Procurement card</dt>
            <dd>{cardLabel(c.card_payment)}</dd>
          </div>
          <div className="wide">
            <dt>Data source</dt>
            <dd>
              {c.source_name} · {formatMonth(c.period)}
            </dd>
          </div>
          <div className="wide">
            <dt>Credit</dt>
            <dd>{detail.reversal === null ? 'Not looked for' : (REVERSAL[detail.reversal] ?? detail.reversal)}</dd>
          </div>
          <div>
            <dt>Evidence</dt>
            <dd>{c.evidence_current ? 'Current' : 'Changed: awaiting a re-run'}</dd>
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
              { id: 'rules', label: 'Rules', panel: () => <Rules detail={detail} /> },
              { id: 'decisions', label: `Decisions (${detail.decisions.length})`, panel: () => <Decisions detail={detail} /> },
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
